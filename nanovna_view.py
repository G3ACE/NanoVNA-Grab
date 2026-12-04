#!/usr/bin/env python3
"""NanoVNA Viewer: live sweep display with marker readouts on every trace."""

import argparse
import json
import math
import os
import signal
import sys
import time
from dataclasses import asdict, dataclass

import serial
from PyQt6.QtCore import QPointF, QRectF, QSettings, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFontDatabase, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QColorDialog, QComboBox,
    QDoubleSpinBox, QHBoxLayout, QHeaderView, QLabel, QMainWindow, QPushButton,
    QSizePolicy, QSpinBox, QSplitter, QTableWidget, QTableWidgetItem, QToolButton,
    QVBoxLayout, QWidget,
)

from nanovna import NanoVNA, find_port

H_DIVS, V_DIVS = 10, 8  # graticule, as on the NanoVNA-H4
# Trace colours as on the device, then extras
COLOURS = ["#ffff00", "#00ffff", "#00ff00", "#ff00ff",
           "#ff8000", "#8080ff", "#ff4040", "#ffffff"]
GRID = QColor(110, 110, 110)


# ---- Formats -------------------------------------------------------------

def logmag(g):
    a = abs(g)
    return 20 * math.log10(a) if a > 0 else -math.inf


def swr(g):
    a = abs(g)
    return (1 + a) / (1 - a) if a < 1 else math.inf


@dataclass(frozen=True)
class Format:
    calc: object       # complex reflection/transmission -> float
    unit: str
    ref_value: float   # value at the reference line
    scale: float       # default units per division
    ref_pos: float     # default reference line, divisions from the bottom
    decimals: int      # default decimal places for readouts
    sources: tuple     # S parameters it makes sense for


FORMATS = {
    "LOGMAG": Format(logmag, "dB", 0, 10, 7, 1, ("S11", "S21")),
    "SWR": Format(swr, "", 1, 0.25, 0, 2, ("S11",)),
}

# Decimal places shown for each format; the user can change these
decimals = {name: f.decimals for name, f in FORMATS.items()}


def format_value(fmt, v):
    if math.isinf(v):
        return "∞" if v > 0 else "-∞"
    unit = FORMATS[fmt].unit
    return f"{v:.{decimals[fmt]}f}" + (f" {unit}" if unit else "")


@dataclass
class Trace:
    source: str = "S11"
    fmt: str = "LOGMAG"
    scale: float = 10
    ref_pos: float = 7
    enabled: bool = True
    colour: str = COLOURS[0]
    axis: bool = False   # show its scale on the left or right of the plot

    def values(self, sweep):
        data = sweep.s11 if self.source == "S11" else sweep.s21
        calc = FORMATS[self.fmt].calc
        return [calc(g) for g in data]

    def label(self):
        f = FORMATS[self.fmt]
        return f"{self.source} {self.fmt} {self.scale:g}{f.unit}/"


# ---- Frequencies ----------------------------------------------------------

def fmt_freq(hz):
    """28000000 -> '28.000 000 MHz', as the device shows it."""
    s = f"{hz / 1e6:.6f}"
    return f"{s[:-3]} {s[-3:]} MHz"


def parse_freq(text):
    """Accepts '7.1M', '7.1 MHz', '144k', '14.2e6', '1G'."""
    t = text.strip().lower().replace(" ", "").replace("_", "").removesuffix("hz")
    mult = {"k": 1e3, "m": 1e6, "g": 1e9}
    if t and t[-1] in mult:
        return float(t[:-1]) * mult[t[-1]]
    return float(t)


def nearest_index(freqs, f):
    return min(range(len(freqs)), key=lambda i: abs(freqs[i] - f))


# ---- Device thread ---------------------------------------------------------

class SweepThread(QThread):
    """Owns the serial port and runs one scan after another."""

    sweep = pyqtSignal(object)
    status = pyqtSignal(str)
    device_setup = pyqtSignal(list, list)  # `trace` and `marker` output on connect

    def __init__(self, port=None):
        super().__init__()
        self.port = port
        self.paused = False
        self.running = True
        self.vna = None

    def stop(self):
        # Let the scan in progress finish, so the device is left sweeping.
        # Only abort it if it is a slow one (narrow IF bandwidth, many points).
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
                    while self.running:
                        if self.paused:
                            self.msleep(50)
                            continue
                        # Read the settings just before scanning, so a change
                        # made on the touchscreen is not overwritten by scan
                        self.sweep.emit(vna.scan(*vna.sweep_settings()))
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
    marker_step = pyqtSignal(int)        # -1 / +1 from the arrow keys

    def __init__(self):
        super().__init__()
        self.sweep = None
        self.traces = []
        self.values = []      # per trace, matching self.traces
        self.markers = []     # sweep point index of each marker
        self.selected = -1
        self.show_values = False  # draw each marker's value beside its flag
        self.font_ = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.font_.setPointSize(9)
        self.setMinimumSize(480, 320)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("Click or drag to move the selected marker; arrow keys step it")

    def set_data(self, sweep, traces, values, markers, selected):
        self.sweep, self.traces, self.values = sweep, traces, values
        self.markers, self.selected = markers, selected
        self.update()

    def area(self):
        line = self.fontMetrics().height()
        return QRectF(56, 6 + 2 * line, self.width() - 112, self.height() - 20 - 6 * line)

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

        visible = [(t, v) for t, v in zip(self.traces, self.values) if t.enabled]

        # Legend across the top, two rows
        x, y = 4, 4
        for n, t in enumerate(self.traces):
            if not t.enabled:
                continue
            text = f"T{n + 1} {t.label()}"
            w = p.fontMetrics().horizontalAdvance(text) + 16
            if x + w > self.width():
                x, y = 4, y + line
            p.setPen(QColor(t.colour))
            p.drawText(QPointF(x, y + p.fontMetrics().ascent()), text)
            x += w

        # Scales: the first trace ticked for an axis on the left, the second on the right
        axes = [t for t, _ in visible if t.axis][:2]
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

        # Selected marker line
        if 0 <= self.selected < len(self.markers):
            x = self.x_of(self.markers[self.selected], area)
            p.setPen(QPen(QColor(200, 200, 200), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x, area.top()), QPointF(x, area.bottom()))

        # Traces
        p.save()
        p.setClipRect(area.adjusted(-1, -1, 1, 1))
        for t, values in visible:
            poly = QPolygonF([QPointF(self.x_of(i, area), self.y_of(t, v, area))
                              for i, v in enumerate(values)])
            p.setPen(QPen(QColor(t.colour), 1.5))
            p.drawPolyline(poly)
        p.restore()

        # Marker flags on every visible trace
        for t, values in visible:
            colour = QColor(t.colour)
            for m, i in enumerate(self.markers):
                x, yv = self.x_of(i, area), self.y_of(t, values[i], area)
                box = QRectF(x - 6, yv - 18, 12, 13)
                p.setPen(QPen(Qt.GlobalColor.white if m == self.selected else colour, 1))
                p.setBrush(Qt.GlobalColor.black)
                p.drawRect(box)
                p.drawLine(QPointF(x, box.bottom()), QPointF(x, yv))
                p.setPen(colour)
                p.drawText(box, Qt.AlignmentFlag.AlignCenter, str(m + 1))

        if self.show_values:
            self.draw_values(p, visible, area)

    def draw_values(self, p, visible, area):
        """Label each marker flag with its value: above the flag, or below the
        marker point if that would overlap a label or flag already there."""
        fm = p.fontMetrics()
        flags, points = [], []
        for t, values in visible:
            for i in self.markers:
                x, yv = self.x_of(i, area), self.y_of(t, values[i], area)
                flags.append(QRectF(x - 6, yv - 18, 12, 13))
                points.append((t, values[i], x, yv))

        # Labels stay within the grid, clear of the legend and frequency scale
        bounds = QRectF(area.left(), area.top() - 6, area.width(), area.height() + 12)
        taken = list(flags)
        for (t, v, x, yv), own_flag in zip(points, flags):
            text = format_value(t.fmt, v)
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
        if self.sweep and event.button() == Qt.MouseButton.LeftButton:
            self.marker_dragged.emit(self.freq_at(event.position().x()))

    def mouseMoveEvent(self, event):
        if self.sweep and event.buttons() & Qt.MouseButton.LeftButton:
            self.marker_dragged.emit(self.freq_at(event.position().x()))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Left:
            self.marker_step.emit(-1)
        elif event.key() == Qt.Key.Key_Right:
            self.marker_step.emit(1)
        else:
            super().keyPressEvent(event)


# ---- Trace list -----------------------------------------------------------

class TraceRow(QWidget):
    changed = pyqtSignal()
    removed = pyqtSignal(object)

    def __init__(self, trace):
        super().__init__()
        self.trace = trace
        self.enabled = QCheckBox()
        self.enabled.setChecked(trace.enabled)
        self.colour = QPushButton()
        self.colour.setFixedSize(22, 22)
        self.colour.setToolTip("Trace colour")
        self.source = QComboBox()
        self.source.addItems(["S11", "S21"])
        self.fmt = QComboBox()
        self.fmt.addItems(FORMATS)
        self.scale = QDoubleSpinBox(decimals=3, minimum=0.001, maximum=1000)
        self.scale.setToolTip("Units per division")
        self.ref = QDoubleSpinBox(decimals=1, minimum=-20, maximum=20, singleStep=1)
        self.axis = QCheckBox("Axis")
        self.axis.setChecked(trace.axis)
        self.axis.setToolTip("Show this trace's scale beside the plot (two at most)")
        remove = QToolButton(text="✕")
        remove.setToolTip("Remove trace")

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.number = QLabel()
        for w in (self.enabled, self.number, self.colour, self.source, self.fmt,
                  QLabel("/div"), self.scale, QLabel("ref line"), self.ref, self.axis, remove):
            layout.addWidget(w)

        self.load()
        self.enabled.toggled.connect(self.edit)
        self.source.currentTextChanged.connect(self.edit)
        self.fmt.currentTextChanged.connect(self.format_changed)
        self.scale.valueChanged.connect(self.edit)
        self.ref.valueChanged.connect(self.edit)
        self.axis.toggled.connect(self.edit)
        self.colour.clicked.connect(self.pick_colour)
        remove.clicked.connect(lambda: self.removed.emit(self))

    def load(self):
        t = self.trace
        for w, v in ((self.source, t.source), (self.fmt, t.fmt)):
            w.blockSignals(True)
            w.setCurrentText(v)
            w.blockSignals(False)
        for w, v in ((self.scale, t.scale), (self.ref, t.ref_pos)):
            w.blockSignals(True)
            w.setValue(v)
            w.blockSignals(False)
        f = FORMATS[t.fmt]
        ref = f"{f.ref_value:g} {f.unit}".strip() if f.unit else f"{t.fmt} {f.ref_value:g}"
        self.ref.setToolTip(f"Grid line where {ref} sits: 0 is the bottom line, "
                            f"{V_DIVS} the top. Moves the trace up or down.")
        allowed = FORMATS[t.fmt].sources
        self.source.setEnabled(len(allowed) > 1)
        self.colour.setStyleSheet(f"background: {t.colour}; border: 1px solid gray;")

    def format_changed(self, fmt):
        f = FORMATS[fmt]
        self.trace.fmt, self.trace.scale, self.trace.ref_pos = fmt, f.scale, f.ref_pos
        if self.trace.source not in f.sources:
            self.trace.source = f.sources[0]
        self.load()
        self.changed.emit()

    def edit(self):
        t = self.trace
        t.enabled = self.enabled.isChecked()
        t.source = self.source.currentText()
        t.scale = self.scale.value()
        t.ref_pos = self.ref.value()
        t.axis = self.axis.isChecked()
        self.changed.emit()

    def pick_colour(self):
        c = QColorDialog.getColor(QColor(self.trace.colour), self, "Trace colour")
        if c.isValid():
            self.trace.colour = c.name()
            self.load()
            self.changed.emit()


class TracePanel(QWidget):
    changed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.rows = []
        self.list = QVBoxLayout()
        add = QPushButton("Add trace")
        add.clicked.connect(self.add)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("<b>Traces</b>"))
        layout.addLayout(self.list)
        layout.addWidget(add, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch(1)

    @property
    def traces(self):
        return [r.trace for r in self.rows]

    def set_traces(self, traces):
        for r in self.rows:
            r.deleteLater()
        self.rows = []
        for t in traces:
            self._append(t)
        self.renumber()
        self.changed.emit()

    def _append(self, trace):
        row = TraceRow(trace)
        row.changed.connect(self.limit_axes)
        row.changed.connect(self.changed)
        row.removed.connect(self.remove)
        self.rows.append(row)
        self.list.addWidget(row)

    def add(self):
        used = {t.colour for t in self.traces}
        colour = next((c for c in COLOURS if c not in used), COLOURS[0])
        self._append(Trace(colour=colour))
        self.renumber()
        self.changed.emit()

    def remove(self, row):
        self.rows.remove(row)
        row.deleteLater()
        self.renumber()
        self.changed.emit()

    def renumber(self):
        for n, r in enumerate(self.rows):
            r.number.setText(f"T{n + 1}")
        self.limit_axes()

    def limit_axes(self):
        """At most two traces can show a scale; give the first trace one if none do."""
        if self.rows and not any(t.axis for t in self.traces):
            self.rows[0].trace.axis = True
            self.rows[0].axis.setChecked(True)
        full = sum(t.axis for t in self.traces) >= 2
        for r in self.rows:
            r.axis.setEnabled(r.trace.axis or not full)


# ---- Main window -------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, port=None):
        super().__init__()
        self.setWindowTitle("NanoVNA Viewer")
        self.settings = QSettings("NanoVNA-Grab", "NanoVNA-Viewer")
        self.sweep = None
        self.updating = False
        self.sweep_times = []

        # Targets the markers were set to; each snaps to the nearest sweep point
        self.markers = json.loads(self.settings.value("markers", "[]"))
        saved_traces = self.settings.value("traces")
        self.have_setup = saved_traces is not None

        self.plot = Plot()
        self.plot.marker_dragged.connect(self.drag_marker)
        self.plot.marker_step.connect(self.step_marker)

        self.traces = TracePanel()
        self.traces.changed.connect(self.traces_changed)

        self.pause = QPushButton("Pause")
        self.show_values = QCheckBox("Marker values on plot")
        self.show_values.setToolTip("Show each marker's value beside its flag")
        self.show_values.toggled.connect(self.set_show_values)
        self.pause.setCheckable(True)
        self.pause.toggled.connect(self.set_paused)

        self.table = QTableWidget(0, 2)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemChanged.connect(self.marker_edited)
        self.table.itemSelectionChanged.connect(self.redraw)
        add = QPushButton("Add marker")
        add.clicked.connect(self.add_marker)
        remove = QPushButton("Remove marker")
        remove.clicked.connect(self.remove_marker)

        right = QVBoxLayout()
        controls = QHBoxLayout()
        controls.addWidget(self.pause)
        controls.addWidget(self.show_values)
        controls.addStretch(1)
        right.addLayout(controls)
        right.addWidget(self.traces, 1)
        right.addLayout(self.decimal_controls())
        top = QWidget()
        top_layout = QHBoxLayout(top)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.addWidget(self.plot, 1)
        top_layout.addLayout(right)

        bottom = QWidget()
        bottom_layout = QVBoxLayout(bottom)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        buttons = QHBoxLayout()
        buttons.addWidget(QLabel("<b>Markers</b>"))
        buttons.addWidget(add)
        buttons.addWidget(remove)
        buttons.addStretch(1)
        buttons.addWidget(QLabel("Double-click a frequency to type one, e.g. 7.1M"))
        bottom_layout.addLayout(buttons)
        bottom_layout.addWidget(self.table)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(top)
        self.splitter.addWidget(bottom)
        self.splitter.setStretchFactor(0, 3)
        self.setCentralWidget(self.splitter)

        self.connection = QLabel()
        self.statusBar().addPermanentWidget(self.connection)

        if saved_traces is not None:
            self.traces.set_traces([Trace(**t) for t in json.loads(saved_traces)])
        else:
            self.traces.set_traces([Trace("S11", "LOGMAG", colour=COLOURS[0]),
                                    Trace("S21", "LOGMAG", colour=COLOURS[1]),
                                    Trace("S11", "SWR", 0.25, 0, colour=COLOURS[2])])
        if self.settings.value("geometry"):
            self.restoreGeometry(self.settings.value("geometry"))
        else:
            self.resize(1100, 750)
        if self.settings.value("splitter"):
            self.splitter.restoreState(self.settings.value("splitter"))
        self.show_values.setChecked(self.settings.value("show_values", False, type=bool))
        self.rebuild_table()

        self.device = SweepThread(port)
        self.device.sweep.connect(self.on_sweep)
        self.device.status.connect(self.connection.setText)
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
            self.markers = [float(l.split()[2]) for l in marker_lines if len(l.split()) == 3]
            self.rebuild_table()
        self.save_state()

    def on_sweep(self, sweep):
        if self.pause.isChecked():
            return
        self.sweep = sweep
        now = time.monotonic()
        self.sweep_times = [t for t in self.sweep_times if now - t < 5] + [now]
        rate = ""
        if len(self.sweep_times) > 1:
            rate = f" · {(len(self.sweep_times) - 1) / (now - self.sweep_times[0]):.1f} sweeps/s"
        self.statusBar().showMessage(f"{sweep.points} points{rate}")
        self.refresh()

    def decimal_controls(self):
        """A row of spin boxes setting the decimal places for each format."""
        saved = json.loads(self.settings.value("decimals", "{}"))
        row = QHBoxLayout()
        row.addWidget(QLabel("Decimal places:"))
        for name in FORMATS:
            if isinstance(saved.get(name), int):
                decimals[name] = saved[name]
            box = QSpinBox(minimum=0, maximum=6, value=decimals[name])
            box.setToolTip(f"Decimal places for {name} values in the table and on the plot")
            box.valueChanged.connect(lambda n, name=name: self.set_decimals(name, n))
            row.addWidget(QLabel(name))
            row.addWidget(box)
        row.addStretch(1)
        return row

    def set_decimals(self, name, n):
        decimals[name] = n
        self.settings.setValue("decimals", json.dumps(decimals))
        self.refresh()

    def set_show_values(self, on):
        self.plot.show_values = on
        self.plot.update()
        self.settings.setValue("show_values", on)

    def set_paused(self, paused):
        self.device.paused = paused
        self.pause.setText("Resume" if paused else "Pause")

    # -- Markers

    def marker_indices(self):
        if self.sweep is None:
            return []
        return [nearest_index(self.sweep.freqs, f) for f in self.markers]

    def selected_marker(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else -1

    def add_marker(self):
        sel = self.selected_marker()
        if self.sweep:
            f = (self.sweep.freqs[0] + self.sweep.freqs[-1]) / 2
        else:
            f = self.markers[sel] if sel >= 0 else 0
        self.markers.append(f)
        self.rebuild_table()
        self.table.selectRow(len(self.markers) - 1)
        self.save_state()

    def remove_marker(self):
        sel = self.selected_marker()
        if sel >= 0:
            del self.markers[sel]
            self.rebuild_table()
            if self.markers:
                self.table.selectRow(min(sel, len(self.markers) - 1))
            self.save_state()

    def drag_marker(self, f):
        sel = self.selected_marker()
        if sel < 0:
            self.add_marker()
            sel = len(self.markers) - 1
        self.markers[sel] = self.sweep.freqs[nearest_index(self.sweep.freqs, f)]
        self.refresh()

    def step_marker(self, step):
        sel = self.selected_marker()
        if sel < 0 or self.sweep is None:
            return
        i = nearest_index(self.sweep.freqs, self.markers[sel]) + step
        i = max(0, min(len(self.sweep.freqs) - 1, i))
        self.markers[sel] = self.sweep.freqs[i]
        self.refresh()

    def marker_edited(self, item):
        if self.updating or item.column() != 1:
            return
        try:
            self.markers[item.row()] = parse_freq(item.text())
        except ValueError:
            self.statusBar().showMessage(f"Not a frequency: {item.text()}", 4000)
        self.refresh()
        self.save_state()

    # -- Display

    def traces_changed(self):
        self.rebuild_table()
        self.save_state()

    def rebuild_table(self):
        """Set up rows and columns: one row per marker, one column per visible trace."""
        self.updating = True
        sel = self.selected_marker()
        visible = [(n, t) for n, t in enumerate(self.traces.traces) if t.enabled]
        self.table.setColumnCount(2 + len(visible))
        self.table.setHorizontalHeaderLabels(
            ["Marker", "Frequency"] + [f"T{n + 1} {t.source} {t.fmt}" for n, t in visible])
        for c, (_, t) in enumerate(visible, start=2):
            self.table.horizontalHeaderItem(c).setForeground(QColor(t.colour).darker(200))
        self.table.setRowCount(len(self.markers))
        for r in range(len(self.markers)):
            for c in range(self.table.columnCount()):
                item = QTableWidgetItem()
                if c != 1:
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if c != 0:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r, c, item)
            self.table.item(r, 0).setText(f"M{r + 1}")
        if 0 <= sel < len(self.markers):
            self.table.selectRow(sel)
        self.updating = False
        self.refresh()

    def refresh(self):
        traces = self.traces.traces
        indices = self.marker_indices()
        values = [t.values(self.sweep) for t in traces] if self.sweep else []

        self.updating = True
        for r, f in enumerate(self.markers):
            item = self.table.item(r, 1)
            if item is None:
                continue
            item.setText(fmt_freq(self.sweep.freqs[indices[r]]) if self.sweep else fmt_freq(f))
            c = 2
            for t, v in zip(traces, values or [None] * len(traces)):
                if not t.enabled:
                    continue
                cell = self.table.item(r, c)
                if cell is not None:
                    cell.setText(format_value(t.fmt, v[indices[r]]) if v else "")
                c += 1
        self.updating = False
        self.plot.set_data(self.sweep, traces, values, indices, self.selected_marker())

    def redraw(self):
        self.plot.set_data(self.sweep, self.traces.traces, self.plot.values,
                           self.marker_indices(), self.selected_marker())

    def save_state(self):
        self.settings.setValue("traces", json.dumps([asdict(t) for t in self.traces.traces]))
        self.settings.setValue("markers", json.dumps(self.markers))

    def closeEvent(self, event):
        self.save_state()
        self.settings.setValue("geometry", self.saveGeometry())
        self.settings.setValue("splitter", self.splitter.saveState())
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

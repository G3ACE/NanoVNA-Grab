#!/usr/bin/env python3
"""Retake the README screenshots in docs/images from a live NanoVNA.

Connect the NanoVNA, close both apps (they need the port), then run from
anywhere:

    python3 docs/make_screenshots.py

It draws the windows off screen, so nothing appears on the desktop, and uses a
throwaway settings folder, so your own viewer settings and memory traces are
not touched. It only reads from the NanoVNA, and checks at the end that the
device's sweep, bandwidth and markers are unchanged.

The viewer starts as on a first run (copying the NanoVNA's traces and
markers), then the script sets up three traces, a delta marker and a marker
searching for the SWR minimum. It assumes the NanoVNA has at least four
markers set; the screenshots will show whatever it is measuring.
"""
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "docs" / "images"

# Before Qt starts: draw off screen, and keep settings away from the user's own
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
SCRATCH = Path(tempfile.mkdtemp(prefix="nanovna-shots-"))
os.environ["XDG_CONFIG_HOME"] = str(SCRATCH / "config")
sys.path.insert(0, str(REPO))
sys.dont_write_bytecode = True

from PyQt6.QtCore import QEvent, QPoint, QRect, QSettings  # noqa: E402
from PyQt6.QtGui import QColor, QFont, QPainter, QPen  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(SCRATCH / "settings"))
import nanovna  # noqa: E402
import nanovna_grab as g  # noqa: E402
import nanovna_view as v  # noqa: E402


def spin(app, seconds):
    """Let Qt run for a while, including deleting replaced widgets."""
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        app.sendPostedEvents(None, QEvent.Type.DeferredDelete.value)
        time.sleep(0.01)


def device_state(port):
    with nanovna.NanoVNA(port) as vna:
        return vna.sweep_settings(), vna.command("bandwidth"), vna.command("marker")


def main():
    port = nanovna.find_port()
    if port is None:
        sys.exit("No NanoVNA found. Is it plugged in and switched on?")
    if nanovna.port_users(port):
        sys.exit(f"{port} is in use by {', '.join(nanovna.port_users(port))}; close it first.")
    before = device_state(port)
    if len(before[2]) < 4:
        sys.exit("The NanoVNA needs at least four markers set for these screenshots.")
    OUT.mkdir(parents=True, exist_ok=True)
    app = QApplication([])

    # ---- the viewer
    w = v.MainWindow(port)
    w.resize(1300, 880)
    w.show()
    spin(app, 3)
    w.traces.set_traces([
        v.Trace("S11", "SWR", 0.25, 0, colour=v.COLOURS[0], axis=True, values_on=True,
                comment="match at CH0"),
        v.Trace("S21", "LOGMAG", 10, 7, colour=v.COLOURS[1], axis=True, values_on=True,
                comment="through to CH1"),
        v.Trace("S11", "SMITH", 1, 0, colour=v.COLOURS[2], values_on=True)])
    spin(app, 1)
    w.markers[3].ref = 2              # M4 relative to M3: a delta marker
    w.rebuild_table()
    w.set_marker_track(1, "min:0")    # M2 follows the SWR minimum
    w.show_lines.setChecked(True)
    w.select_marker(0)
    spin(app, 3)
    w.plots.setSizes([820, 470])
    spin(app, 1)
    img = w.grab().toImage()
    img.save(str(OUT / "viewer.png"))

    def rect_of(widget):
        return QRect(widget.mapTo(w, QPoint(0, 0)), widget.size())

    # Numbered callouts for the README's tour, each placed in empty space
    mb = w.menuBar()
    last = mb.actionGeometry(mb.actions()[-1])
    ifbw, pause = rect_of(w.controls.ifbw), rect_of(w.pause)
    band = rect_of(w.controls.band_buttons[-1])
    slider = rect_of(w.controls.slider)
    plot, chart = rect_of(w.plot), rect_of(w.chart)
    lines, label = rect_of(w.show_lines), rect_of(w.snap_label)
    table = rect_of(w.table)
    head = w.table.horizontalHeader().height()
    row = w.table.rowHeight(0)
    spots = [
        (1, last.right() + 24, last.center().y()),                  # menus
        (2, (ifbw.right() + pause.left()) // 2, ifbw.center().y()),  # frequency range
        (3, band.right() + 28, band.center().y()),                  # bands
        (4, slider.left() - 6, slider.top() + 10),                  # range slider
        (5, plot.center().x(), plot.top() + 14),                    # plot
        (6, chart.right() - 22, chart.top() + 14),                  # Smith chart
        (7, (lines.right() + label.left()) // 2, lines.center().y()),  # buttons
        (8, table.right() - 40, table.top() + head + row * (w.first_trace_row + 2) + row // 2),  # traces
        (9, table.left() + 28, table.top() + head + row // 2),      # markers
    ]
    marked = img.copy()
    p = QPainter(marked)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    font = QFont()
    font.setBold(True)
    font.setPointSize(11)
    p.setFont(font)
    for n, x, y in spots:
        p.setPen(QPen(QColor("#d01010"), 2))
        p.setBrush(QColor("#d01010"))
        p.drawEllipse(QPoint(x, y), 12, 12)
        p.setPen(QColor("white"))
        p.drawText(QRect(x - 12, y - 12, 24, 24), 0x84, str(n))  # centred
    p.end()
    marked.save(str(OUT / "viewer-tour.png"))

    # Close-ups
    c = rect_of(w.controls)
    img.copy(QRect(0, c.top(), img.width(), c.height())).save(str(OUT / "viewer-controls.png"))
    top = rect_of(w.show_lines).top() - 8
    bottom = rect_of(w.table).bottom()
    img.copy(QRect(0, top, img.width(), bottom - top + 2)).save(str(OUT / "viewer-grid.png"))
    w.chart.grab().save(str(OUT / "viewer-smith.png"))

    # A marker's ▾ menu, and the File menu
    def menu_shot(menu, name, at):
        menu.popup(at)
        spin(app, 0.4)
        menu.grab().save(str(OUT / name))
        menu.hide()
        spin(app, 0.1)

    button = w.table.cellWidget(0, w.TRACE_COLS).findChildren(v.QToolButton)[0]
    menu = button.menu()
    w.marker_menu(0, menu)
    menu_shot(menu, "viewer-marker-menu.png", button.mapToGlobal(QPoint(0, button.height())))
    menu_shot(mb.actions()[0].menu(), "viewer-menu-file.png", QPoint(0, 0))
    w.close()
    spin(app, 1)

    # ---- the screen grabber
    gw = g.MainWindow(port)
    gw.resize(560, 520)
    gw.show()
    spin(app, 4)
    gw.grab().save(str(OUT / "grab.png"))
    gw.close()
    spin(app, 1)

    after = device_state(port)
    print("NanoVNA settings unchanged:", after == before)
    for f in sorted(OUT.glob("*.png")):
        print(f"  {f.relative_to(REPO)}: {f.stat().st_size // 1024} kB")


if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(SCRATCH, ignore_errors=True)  # the throwaway settings

#!/usr/bin/env python3
"""Live view and snapshot tool for the NanoVNA-H4 screen."""

import argparse
import queue
import re
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

import serial
from serial.tools import list_ports
from PyQt6.QtCore import QPoint, QRect, QSettings, QStandardPaths, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import QImage, QKeySequence, QPainter, QShortcut
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

WIDTH, HEIGHT = 480, 320
FRAME_BYTES = WIDTH * HEIGHT * 2
USB_ID = (0x0483, 0x5740)  # STM32 virtual COM port used by the NanoVNA
PROMPT = b"ch> "
# The NanoVNA cannot sweep while it is sending its screen. Back-to-back captures
# stall the measurement, so leave it this long (seconds) between them.
CAPTURE_GAP = 0.2


def find_port():
    for port in list_ports.comports():
        if (port.vid, port.pid) == USB_ID:
            return port.device
    return None


class DeviceThread(QThread):
    """Owns the serial port: captures frames and sends touch events."""

    frame = pyqtSignal(QImage)
    status = pyqtSignal(str)

    def __init__(self, port=None):
        super().__init__()
        self.port = port
        self.paused = False
        self.taps = queue.Queue()
        self.running = True

    def stop(self):
        self.running = False
        self.wait()

    def run(self):
        while self.running:
            port = self.port or find_port()
            if port is None:
                self.status.emit("Waiting for NanoVNA...")
                self.msleep(1000)
                continue
            try:
                with serial.Serial(port, 115200, timeout=2, write_timeout=2) as ser:
                    # Flush any half-typed command left in the device's shell
                    ser.write(b"\r")
                    time.sleep(0.2)
                    self.status.emit(f"Connected to {port}")
                    self.serve(ser)
            except (serial.SerialException, OSError) as e:
                self.status.emit(f"{port}: {e}")
                self.msleep(1000)

    def serve(self, ser):
        while self.running:
            try:
                x, y = self.taps.get_nowait()
            except queue.Empty:
                pass
            else:
                self.tap(ser, x, y)
                continue

            if self.paused:
                self.msleep(50)
                continue
            self.frame.emit(self.capture(ser))
            time.sleep(CAPTURE_GAP)

    def command(self, ser, line):
        """Send a shell command and consume its echo."""
        ser.reset_input_buffer()
        ser.write(line + b"\r")
        echo = line + b"\r\n"
        if not ser.read_until(echo).endswith(echo):
            raise serial.SerialException("no response from device")

    def prompt(self, ser):
        if not ser.read_until(PROMPT).endswith(PROMPT):
            raise serial.SerialException("device did not return a prompt")

    def capture(self, ser):
        self.command(ser, b"capture")
        data = ser.read(FRAME_BYTES)
        if len(data) != FRAME_BYTES:
            raise serial.SerialException(f"short frame ({len(data)} bytes)")
        self.prompt(ser)

        # Device sends big-endian RGB565; Qt wants host (little-endian) order
        pixels = bytearray(FRAME_BYTES)
        pixels[0::2] = data[1::2]
        pixels[1::2] = data[0::2]
        image = QImage(bytes(pixels), WIDTH, HEIGHT, WIDTH * 2, QImage.Format.Format_RGB16)
        return image.convertToFormat(QImage.Format.Format_RGB32)

    def tap(self, ser, x, y):
        self.command(ser, f"touch {x} {y}".encode())
        self.prompt(ser)
        time.sleep(0.1)  # give the firmware time to register the press
        self.command(ser, f"release {x} {y}".encode())
        self.prompt(ser)
        time.sleep(0.1)  # and to redraw before the next capture


class ScreenView(QWidget):
    """Draws the frame scaled to fit, keeping aspect ratio and sharp pixels."""

    clicked = pyqtSignal(int, int)  # in NanoVNA screen coordinates

    def __init__(self):
        super().__init__()
        self.image = None
        self.setMinimumSize(WIDTH, HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_image(self, image):
        self.image = image
        self.update()

    def target(self):
        scale = min(self.width() / WIDTH, self.height() / HEIGHT)
        w, h = round(WIDTH * scale), round(HEIGHT * scale)
        return QRect((self.width() - w) // 2, (self.height() - h) // 2, w, h)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self.image is None:
            painter.setPen(Qt.GlobalColor.gray)
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "No signal")
        else:
            painter.drawImage(self.target(), self.image)

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        area = self.target()
        pos: QPoint = event.position().toPoint()
        if area.contains(pos):
            self.clicked.emit((pos.x() - area.x()) * WIDTH // area.width(),
                              (pos.y() - area.y()) * HEIGHT // area.height())


class MainWindow(QMainWindow):
    def __init__(self, port=None):
        super().__init__()
        self.setWindowTitle("NanoVNA Grab")
        self.settings = QSettings("NanoVNA-Grab", "NanoVNA-Grab")

        pictures = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.PicturesLocation)
        default_folder = str(Path(pictures or Path.home()) / "NanoVNA")

        self.view = ScreenView()
        self.view.clicked.connect(self.on_click)

        self.folder = QLineEdit(self.settings.value("folder", default_folder))
        self.folder.setReadOnly(True)
        browse = QPushButton("Browse...")
        browse.clicked.connect(self.choose_folder)

        self.label = QLineEdit(self.settings.value("label", ""))
        self.label.setPlaceholderText("nanovna")
        self.label.returnPressed.connect(self.save)

        self.capture_button = QPushButton("Capture")
        self.capture_button.setToolTip("Save a snapshot (Ctrl+S)")
        self.capture_button.clicked.connect(self.save)
        self.pause_button = QPushButton("Pause")
        self.pause_button.setCheckable(True)
        self.pause_button.setToolTip("Freeze the display (Ctrl+P)")
        self.pause_button.toggled.connect(self.set_paused)
        self.copy_button = QPushButton("Copy")
        self.copy_button.setToolTip("Copy to clipboard (Ctrl+Shift+C)")
        self.copy_button.clicked.connect(self.copy)
        self.remote = QCheckBox("Remote touch")
        self.remote.setToolTip("Clicks on the image press the NanoVNA touchscreen")

        for button in (self.capture_button, self.copy_button):
            button.setEnabled(False)

        QShortcut(QKeySequence("Ctrl+S"), self, self.save)
        QShortcut(QKeySequence("Ctrl+P"), self, self.pause_button.toggle)
        QShortcut(QKeySequence("Ctrl+Shift+C"), self, self.copy)

        folder_row = QHBoxLayout()
        folder_row.addWidget(QLabel("Folder:"))
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)

        label_row = QHBoxLayout()
        label_row.addWidget(QLabel("Label:"))
        label_row.addWidget(self.label, 1)

        button_row = QHBoxLayout()
        button_row.addWidget(self.capture_button)
        button_row.addWidget(self.pause_button)
        button_row.addWidget(self.copy_button)
        button_row.addStretch(1)
        button_row.addWidget(self.remote)

        layout = QVBoxLayout()
        layout.addWidget(self.view, 1)
        layout.addLayout(folder_row)
        layout.addLayout(label_row)
        layout.addLayout(button_row)
        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

        self.connection = QLabel()
        self.statusBar().addPermanentWidget(self.connection)

        geometry = self.settings.value("geometry")
        if geometry:
            self.restoreGeometry(geometry)

        self.device = DeviceThread(port)
        self.device.frame.connect(self.on_frame)
        self.device.status.connect(self.connection.setText)
        self.device.start()

    def on_frame(self, image):
        if self.pause_button.isChecked():
            return  # a capture already in flight when Pause was pressed
        self.view.set_image(image)
        self.capture_button.setEnabled(True)
        self.copy_button.setEnabled(True)

    def on_click(self, x, y):
        # Not while paused: the frozen image may no longer match the device
        if self.remote.isChecked() and not self.pause_button.isChecked():
            self.device.taps.put((x, y))

    def set_paused(self, paused):
        self.device.paused = paused
        self.pause_button.setText("Resume" if paused else "Pause")

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Snapshot folder", self.folder.text())
        if folder:
            self.folder.setText(folder)
            self.settings.setValue("folder", folder)

    def save(self):
        image = self.view.image
        if image is None:
            return
        label = re.sub(r"[^\w.+-]+", "_", self.label.text()).strip("._") or "nanovna"
        stem = f"{label}_{datetime.now():%Y%m%d_%H%M%S}"
        folder = Path(self.folder.text())
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            self.statusBar().showMessage(f"Cannot create folder: {e}")
            return

        path, n = folder / f"{stem}.png", 1
        while path.exists():
            n += 1
            path = folder / f"{stem}_{n}.png"

        if image.save(str(path), "PNG"):
            self.statusBar().showMessage(f"Saved {path.name}", 5000)
        else:
            self.statusBar().showMessage(f"Could not save {path}")

    def copy(self):
        if self.view.image is not None:
            QApplication.clipboard().setImage(self.view.image)
            self.statusBar().showMessage("Copied to clipboard", 3000)

    def closeEvent(self, event):
        self.settings.setValue("label", self.label.text())
        self.settings.setValue("geometry", self.saveGeometry())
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

    sys.exit(app.exec())


if __name__ == "__main__":
    main()

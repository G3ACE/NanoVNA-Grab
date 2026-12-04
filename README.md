# NanoVNA-Grab
Simple utility to capture the screen on a Nano VNA H4

## Usage

    pip install -r requirements.txt
    python3 nanovna_grab.py                      # auto-detects the NanoVNA
    python3 nanovna_grab.py --port /dev/ttyACM0  # or name the port

The live view updates about 1.5 times a second. Faster polling stops the
NanoVNA from sweeping, so the app pauses briefly between captures.

| Control | Shortcut | Action |
|---|---|---|
| Capture | Ctrl+S, or Enter in the label box | Save a PNG as `<label>_YYYYMMDD_HHMMSS.png` |
| Pause / Resume | Ctrl+P | Freeze the display |
| Copy | Ctrl+Shift+C | Copy the image to the clipboard |
| Remote touch | | When ticked, clicking the image taps the NanoVNA screen |

Remote touch sends single taps only (no dragging or long press) and needs
firmware with the `touch` and `release` commands. Tested with DiSlord 1.2.14.

On Linux, if you get "permission denied" on the port, add yourself to the
`dialout` group and log in again.

## Viewer (work in progress)

    python3 nanovna_view.py

Reads the raw sweep data and draws its own display, with a marker table that
shows every marker on every trace. On first run it copies the traces and
markers set up on the device. LOGMAG and SWR only so far; see
[docs/viewer-spec.md](docs/viewer-spec.md) for what is planned.

- Click or drag on the plot to move the selected marker; arrow keys step it.
- Double-click a marker frequency to type one, e.g. `7.1M`.

Only one of the two apps can use the NanoVNA at a time.

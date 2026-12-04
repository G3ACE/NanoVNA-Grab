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

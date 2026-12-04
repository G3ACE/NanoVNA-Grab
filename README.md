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

Reads the raw sweep data and draws its own display. Below the charts, a grid
has a row per trace (its settings, then its reading at every marker) and a
column per marker. On first run it copies the traces and
markers set up on the device. Rectangular plots of LOGMAG, return loss, SWR, phase, group delay, R, X,
|Z|, equivalent series L and C, linear magnitude, real and imaginary parts;
SMITH (S11, read as R + jX) and POLAR (magnitude and angle) traces appear
on a chart beside the rectangular plot, which hides if only charts are shown; see
[docs/viewer-spec.md](docs/viewer-spec.md) for what is planned.

- Click a marker's flag (or near its line) to select it, then drag or use the
  arrow keys to move it. Click outside the grid, or press Escape, to select
  none. Add markers with Add marker.
- Type a marker's frequency into its box at the top of its column (MHz, or
  with a unit such as `7100k`). Its ▾ button holds Relative to, Search and
  Remove marker.
- Click a trace's colour swatch to show or hide it; right-click the swatch or
  the row for its colour or to remove it.
- "Relative to" makes a delta marker, showing its
  readings as differences from another marker, and "Search" keeps a marker on
  the minimum or maximum of a trace every sweep. Setting Search back to "—"
  returns the marker to where it was; "Stop here" leaves it where the search
  found. Moving it by hand also ends the search.
- History saves the table's markers as well as the NanoVNA's own; the two are
  separate sets, and the viewer only copies the device's on its first run.
- Start, stop, centre and span take `7.1`, `7.1M`, `7100k` or `7100000 Hz`;
  press Enter to apply, Escape to cancel. A plain number below 100000 is MHz.
- The Range slider: drag the middle handle to move the sweep, and either edge
  to widen or narrow it around its centre; the device follows as you drag.
  Clicking the bar centres the sweep there. The boxes at its ends set the
  bar's own range, which widens by itself if the sweep goes outside it.
- Snapshot (Ctrl+S) saves `<label>_YYYYMMDD_HHMMSS` as .png (charts and grid),
  .csv (marker readings as numbers) and, if ticked in its menu, .s2p (the whole
  sweep; S12 and S22 are written as 0, as the NanoVNA does not measure them).
  Its menu also sets the folder and copies the display to the clipboard.
- Average smooths readings over 1 to 16 sweeps (done in the app; it restarts
  when the sweep changes). Calibration Recall / Save load or store the
  NanoVNA's slots 0 to 6, after asking.
- Back returns to the previous settings (range, points, IF bandwidth and the
  NanoVNA's markers); History lists recent ones. Clicking the selected band
  again goes back to the range before it.
- Band buttons set the sweep to a band. Edit... opens the list
  (`~/.config/NanoVNA-Grab/bands.json`); changes appear as soon as it is saved.
- Narrow IF bandwidths are slow: one 101-point sweep takes about 0.2 s at
  4000 Hz, 2.3 s at 100 Hz and 20 s at 10 Hz.

Only one of the two apps can use the NanoVNA at a time.

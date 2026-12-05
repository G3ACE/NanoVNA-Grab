# NanoVNA-Grab

Two desktop apps for a NanoVNA-H4 connected by USB:

- **`nanovna_grab.py`** shows the NanoVNA's own screen live, and saves or
  copies it.
- **`nanovna_view.py`** reads the measurements and draws its own display, with
  every marker read on every trace, Smith and polar charts, and dedicated
  sweep controls.

Tested with DiSlord firmware 1.2.14. Only one of the apps can use the NanoVNA
at a time.

## Install

    pip install -r requirements.txt

On Linux, if you get "permission denied" on the port, add yourself to the
`dialout` group and log in again. Both apps find the NanoVNA by themselves, or
take `--port /dev/ttyACM0`.

## Screen grabber

    python3 nanovna_grab.py

The live view updates about 1.5 times a second. Faster polling stops the
NanoVNA from sweeping, so the app pauses briefly between captures.

| Control | Shortcut | Action |
|---|---|---|
| Capture | Ctrl+S, or Enter in the label box | Save a PNG as `<label>_YYYYMMDD_HHMMSS.png` |
| Pause / Resume | Ctrl+P | Freeze the display |
| Copy | Ctrl+Shift+C | Copy the image to the clipboard |
| Remote touch | | When ticked, clicking the image taps the NanoVNA screen |

Remote touch sends single taps only (no dragging or long press) and needs
firmware with the `touch` and `release` commands.

## Viewer

    python3 nanovna_view.py

The window has the sweep controls at the top, the charts in the middle (a
rectangular plot, and a Smith or polar chart when a trace uses one) and a grid
at the bottom: a row per trace, with its settings and then its reading at
every marker, and a column per marker. On its first run the viewer copies the
traces and markers set up on the NanoVNA.

### Traces

- Formats: LOGMAG, return loss, SWR, phase, group delay, R, X, |Z|, equivalent
  series L and C, linear magnitude, real and imaginary parts, Smith (read as
  R + jX) and polar (magnitude and angle).
- Click a trace's colour swatch to show or hide it; right-click the swatch or
  the row to change its colour or remove it.
- /div and Ref line set the scale and which grid line (0 bottom, 8 top) holds
  the reference value, such as 0 dB or SWR 1. Tick Axis on up to two traces to
  show their scales beside the plot. Decimals sets the trace's decimal places.

### Markers

- Add markers with Add marker. Type a marker's frequency into its box at the
  top of its column (MHz, or with a unit such as `7100k`).
- On the plot or chart, click a marker's flag (or near its line) to select it,
  then drag it or use the arrow keys. Click outside the grid, or press Escape,
  to select none.
- Each marker's ▾ button holds Relative to, Search and Remove marker.
  Relative to shows readings as differences from another marker. Search keeps
  the marker on a trace's minimum or maximum every sweep; setting it back to
  None returns the marker to where it was, and Stop here leaves it there.
- Tick boxes show marker values on the plot, on the Smith/polar chart, and
  lines through every marker with their frequencies along the top.

### Sweep

- Start, stop, centre and span take `7.1`, `7.1M`, `7100k` or `7100000 Hz`
  and apply on Enter or when you leave the box; Escape cancels. A plain number
  below 100000 is MHz. The NanoVNA accepts 1.6 kHz to 2 GHz.
- The Range slider: drag the middle handle to move the sweep, and either edge
  to widen or narrow it around its centre; the NanoVNA follows as you drag.
  The boxes at its ends set the slider's own range.
- Band buttons set the sweep to a band; clicking the selected one again goes
  back. Sweep > Edit the band list opens the list
  (`~/.config/NanoVNA-Grab/bands.json`), and changes appear when it is saved.
- Back (Alt+Left) returns to the previous settings (range, points, IF bandwidth
  and both sets of markers); Sweep > History lists recent ones.
- Narrow IF bandwidths are slow: one 101-point sweep takes about 0.2 s at
  4000 Hz, 2.3 s at 100 Hz and 20 s at 10 Hz. Average smooths readings over
  1 to 16 sweeps.

### Saving and calibration

- Snapshot (Ctrl+S) saves `<label>_YYYYMMDD_HHMMSS` as .png (charts and grid),
  .csv (marker readings as numbers) and, if ticked in the File menu, .s2p (the
  whole sweep; S12 and S22 are written as 0, as the NanoVNA does not measure
  them). The File menu also sets the folder and copies the display to the
  clipboard (Ctrl+Shift+C).
- Device > Calibration recalls or saves the NanoVNA's slots 0 to 6, after
  asking.
- Pause (Ctrl+P) freezes the display; Help > Keyboard and mouse lists the
  shortcuts.

### Good to know

- The viewer's markers and the NanoVNA's own are separate. When a sweep change
  moves the NanoVNA's markers, the viewer puts them back once the sweep covers
  them again; the last one put back becomes the active marker.
- Electrical delay and S21 offset set on the NanoVNA are not applied to the
  viewer's readings.

[docs/viewer-spec.md](docs/viewer-spec.md) describes the design and the
NanoVNA behaviour it works around.

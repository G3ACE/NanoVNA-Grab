# NanoVNA Viewer: proposal spec

Status: draft for review. Nothing here is built yet.

## Goal

A desktop app that reads the raw sweep data from a NanoVNA-H4 and draws its own
display, styled like the NanoVNA screen. It removes two limits of the device UI:

- The device shows marker readouts for the active trace only. The viewer shows
  every marker on every trace at once.
- Common settings are buried in touch menus. The viewer gives them dedicated
  controls.

It is a separate app, `nanovna_view.py`. The screen-grab app stays as it is.
Only one of the two can use the serial port at a time.

## What the device provides

Checked against firmware DiSlord 1.2.14 on a NanoVNA-H4:

| Command | Returns | Time |
|---|---|---|
| `data 0` / `data 1` | Complex S11 / S21 at each sweep point | ~30 ms / ~20 ms at 101 points |
| `frequencies` | Frequency of each point | ~27 ms |
| `sweep` | Start, stop, points | ~5 ms |
| `bandwidth`, `edelay`, `s21offset` | Settings that affect the data | a few ms each |

Commands the viewer will send to change settings: `sweep start/stop/center/span/points`,
`bandwidth`, `recall`, `save`, `pause`, `resume`.

The device can sweep up to 401 points (`info` reports `p:401`).

## Design decisions

1. **The app owns the display.** The viewer reads the sweep settings and raw
   S11/S21 data only. Traces and markers are set up in the app and never pushed
   to the device. This allows more than 4 traces and markers and avoids
   conflicts with the device menus. The device screen keeps doing its own thing.
2. **All drawing uses Qt (`QPainter`), with no plotting library.** That makes it
   straightforward to copy the NanoVNA look (black background, dotted
   graticule, coloured traces, numbered marker flags), and adds no new
   dependencies beyond PyQt6 and pyserial. At 401 points per trace, plain
   Python is fast enough, so numpy is not needed.
3. **The serial code is shared.** It moves into a small module, `nanovna.py`,
   used by both apps, with a device class that runs commands and parses replies.

## Window layout

```
+--------------------------------------------------------------+
| [Start][Stop] | [Center][Span] | Points [101 v] | IFBW [v]    |
| Bands: [160][80][40][20][15][10][6][2][70cm] [Edit...]        |
| Cal: [Recall 0-6 v] [Save...]   Avg [1 v]   [Pause] [Snapshot]|
+----------------------------------------+---------------------+
|                                        | Traces              |
|     Rectangular plot                   |  [x] 1 S11 SWR      |
|     (all rectangular traces overlaid)  |  [x] 2 S21 LOGMAG   |
|                                        |  [ ] 3 S11 PHASE    |
|                                        |  [+ add trace]      |
+----------------------------------------+ Markers             |
|     Smith / polar plot                 |  1  28.000 MHz      |
|     (shown when a trace uses one)      |  2  50.000 MHz [+]  |
+----------------------------------------+---------------------+
| Marker table                                                 |
|      Freq        | Tr1 SWR | Tr2 S21 dB | Tr3 phase | R+jX   |
|  M1  28.000 MHz  | 1.405   | -48.04     | -48.3°    | ...    |
|  M2  50.000 MHz  | 1.354   | -42.80     | ...       | ...    |
+--------------------------------------------------------------+
| Connected /dev/ttyACM0 · 101 pts · 2.1 sweeps/s              |
+--------------------------------------------------------------+
```

Rectangular traces share one plot, as on the device, and each trace has its own
vertical scale. Smith and polar traces appear in a second panel that is only
shown when one of them is in use.

## Traces

Each trace has: on/off, source (S11 or S21), format, colour, scale/div and
reference position (or auto-scale). Defaults copy the device's 4 traces.

| Format | Source | Value |
|---|---|---|
| LOGMAG | S11, S21 | 20·log10\|Γ\| dB |
| Return loss | S11 | −20·log10\|Γ\| dB |
| PHASE | S11, S21 | arg Γ, degrees |
| Group delay | S11, S21 | −dφ/dω, ns |
| SWR | S11 | (1+\|Γ\|)/(1−\|Γ\|) |
| R, X, \|Z\| | S11 | Z = 50·(1+Γ)/(1−Γ) |
| Equivalent L / C | S11 | From X and frequency |
| Linear magnitude, real, imag | S11, S21 | Direct |
| Smith | S11 | Γ on Smith grid, readout R+jX |
| Polar | S11, S21 | Γ on polar grid |

Electrical delay and S21 offset are read from the device and applied, so values
match the device screen.

## Markers

- Unlimited markers, each set by frequency (typed in, dragged on the plot, or
  arrow keys to step one point).
- Each marker can be **normal** or **delta** (relative to another marker).
- **Search helpers:** jump to the minimum or maximum of a chosen trace, and track
  it on every sweep. This covers "find SWR minimum" for antennas.
- The marker table shows **every marker × every visible trace**, each in that
  trace's format, plus an optional impedance column (R+jX and equivalent L/C).
- Markers sit on sweep points, as on the device. Interpolating between points is
  a possible later addition.

## Device controls

| Control | Action |
|---|---|
| Start / Stop, Center / Span | Text fields that accept `7.1M`, `144k`, `14.2e6`; sends `sweep` |
| Points | 11, 51, 101, 201, 401 |
| IF bandwidth | The device's bandwidth steps; slower is less noisy |
| Averaging | Done in the app, over the last N sweeps |
| Band presets | One click sets start/stop. Ham bands 160 m to 70 cm by default, editable in a JSON file |
| Cal recall / save | Slot 0–6. Save asks for confirmation, as it overwrites the slot. Calibration itself stays on the device |
| Pause / Resume | Freeze the display (and the device sweep) |

The current device settings are read on connect and shown in the controls. Any
change made on the device touchscreen is picked up on the next poll.

## Snapshot

One button saves to a chosen folder with a label, as in the grab app:

- `label_YYYYMMDD_HHMMSS.png`: the plots and marker table.
- `label_YYYYMMDD_HHMMSS.csv`: the marker table.
- Optional `label_YYYYMMDD_HHMMSS.s2p`: the full sweep as a Touchstone file,
  which opens in other RF tools.

Copy to clipboard is also available, as in the grab app.

## Data flow

A worker thread owns the serial port and loops:

1. Send any queued setting changes.
2. Read `sweep` (and the bandwidth and device markers every 2 s).
3. Read `data 0` and `data 1` (and `frequencies` when the sweep changes),
   while the device keeps sweeping.
4. Emit one sweep object (frequencies, S11, S21, settings) to the UI.

The UI recalculates traces and markers from each sweep. App settings (traces,
markers, folder, window layout) are saved between runs with `QSettings`.

## Timing tests (done)

Measured on the H4 at 10–210 MHz, IF bandwidth 4 kHz:

| Test | Result |
|---|---|
| Two `data 0` reads 50 ms apart, device sweeping | 22–45 of 101 points differ: a read contains points from two sweeps |
| Same, after `pause` | 0 points differ: `pause` freezes the data |
| `scan <start> <stop> 101 7` | 0.21–0.26 s, returns frequency, S11 and S21 on each line |
| `scan <start> <stop> 401 7` | 0.83 s |
| Polling `data 0` + `data 1` back to back | ~25 reads/s, no stall seen (unlike `capture`) |

Conclusions, revised after building stage 3:

1. **Read the device's data; don't `scan`.** The first version used `scan`,
   which returns one complete sweep. But on DiSlord 1.2.14, every `scan`,
   `sweep` or `resume` can move each device marker down one point (seen at
   7.0–7.2 MHz, not at 7.0–7.3 or 144–146 MHz), so scanning several times a
   second walked the markers off. `scan` also paused the device's own sweep.
   Reading `data 0` and `data 1` changes nothing on the device. The cost is
   that a read can mix points from two consecutive sweeps, as the device's own
   screen does.
2. **Changing the sweep moves the device's markers** (out-of-range ones go to
   the nearest end; in range ones can slip a point). The app remembers each
   marker's frequency and puts it back when the sweep covers it again.
3. Scan time depends on IF bandwidth (101 points, 10–210 MHz): 0.22 s at
   4000 Hz, 0.45 s at 1000 Hz, 2.3 s at 100 Hz, so about 20 s at 10 Hz.
4. Aborting a command part way while the device is sending (for example by
   killing the program) can leave the device unresponsive until it is power
   cycled. On quit, the app lets the command in progress finish.

## Settings history

Each range visited is saved with its points, IF bandwidth and the device's
marker frequencies (one entry per range, newest last, 30 at most, kept between
runs). Back returns to the previous entry; the History menu lists them all.
Going back sets the device's bandwidth, sweep and markers. Setting a marker
also makes it the active one, and the firmware cannot report which was
active, so afterwards the highest-numbered marker is active.

## Build order

1. Shared `nanovna.py` serial module, and move the grab app onto it.
2. Worker thread, a single rectangular plot, LOGMAG and SWR, and the marker
   table across all traces. This is the core feature and the first useful
   version.
3. Sweep controls, points, IF bandwidth, band presets.
4. Remaining rectangular formats, delta markers, min/max search.
5. Smith and polar panel.
6. Cal recall/save, averaging, snapshot (PNG, CSV, Touchstone).

## Out of scope for the first version

- Running a calibration from the app.
- Time-domain (TDR) transforms.
- Pushing traces and markers to the device.
- Supporting other NanoVNA models. The code assumes the H4 but should mostly
  work on others.

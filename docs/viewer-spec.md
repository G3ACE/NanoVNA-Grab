# NanoVNA Viewer: design

Status: built. This describes `nanovna_view.py` as it is, the NanoVNA behaviour
it works around, and what was left for later.

## Goal

A desktop app that reads the raw sweep data from a NanoVNA-H4 and draws its own
display, styled like the NanoVNA screen. It removes two limits of the device UI:

- The device shows marker readouts for the active trace only. The viewer shows
  every marker on every trace at once.
- Common settings are buried in touch menus. The viewer gives them dedicated
  controls.

It is a separate app from the screen grabber, `nanovna_grab.py`. Both use the
serial module `nanovna.py`, and only one can use the port at a time: the module
refuses a port another program has open and locks it against new ones.

## Design decisions

1. **The app owns its display.** Traces and markers are set up in the app and
   never sent to the device, so there can be any number of each, and the device
   screen keeps its own setup. The viewer copies the device's traces and
   markers only on its first run.
2. **All drawing uses Qt (`QPainter`), with no plotting library.** That copies
   the NanoVNA look (black background, dotted graticule, coloured traces,
   marker triangles) and needs only PyQt6 and pyserial. Plain Python is
   fast enough at 401 points.
3. **Read the device's data; don't `scan`.** See "Device behaviour" below.
4. **The device's own markers are looked after.** Changing the sweep moves
   them, so the viewer remembers what each was set to and puts it back.

## Window

```
+--------------------------------------------------------------------------+
| File  Sweep  Device  Help                                                |
| ◀Back  Start Stop Centre Span  Points  IF bandwidth                Pause |
| Bands 160m 80m … 2m 70cm                                     Average [1] |
| Range [from] |-------[====◆====]----------| [to]                         |
+-------------------------------------------+------------------------------+
|  Rectangular plot                         |  Smith / polar chart         |
|  (hidden if only chart traces are shown)  |  (shown when a trace uses it)|
+-------------------------------------------+------------------------------+
| Traces and markers [Add trace] [Store memory] [Add marker] [Remove marker]|
|   ☐ Marker lines                                [snapshot label][Snapshot]|
| Trace Source Format /div Ref Axis Values Decimals | M1     | M2    | M3 Δ M1 |
|                     Marker frequency (MHz)        | 7.10 ▾ | 7.40 ▾| 6.80 ▾  |
|                     Δf from its reference         |        |       | -0.30 MHz|
| ■ T1  S11  SWR    0.5  0.0  ☑   ☑     2           |  1.20  |  5.13 | Δ +4.23 |
| ■ T2  S11  SMITH  …    …    ☐   ☐     1           | 60+j0 Ω| …     | …       |
| ■ T1a S11  SWR    0.5  0.0  ☐   ☑     2           |  1.41  |  4.02 | Δ +2.61 |
+--------------------------------------------------------------------------+
| status messages                    101 points · 4.4 sweeps/s · Connected |
+--------------------------------------------------------------------------+
```

The traces and markers row is one line in the window; it is split above only
to fit. In the grid, "Ref" stands for the Ref line heading, and the Comment
column, after the markers, is left out to fit. Window layout, the plot/chart split and all settings are kept between
runs with `QSettings`. The narrowest the window can be is about 1130 px, set
by the frequency row.

Less used commands are in the menu bar:

| Menu | Items |
|---|---|
| File | Snapshot (Ctrl+S), snapshot folder, include Touchstone .s2p, open the snapshot folder, copy the display (Ctrl+Shift+C), copy the whole window (Ctrl+Alt+C), quit (Ctrl+Q) |
| Sweep | Back (Alt+Left), History, Pause (Ctrl+P), edit the band list |
| Device | Calibration: recall slot 0–6, save to slot 0–6 |
| Help | Keyboard and mouse, About |

The plot keeps one row for marker frequencies above its grid whether marker
lines are on or not, so its height does not change when they are toggled;
extra rows for crowded labels hang just inside the grid.

## Traces

Each trace has a colour swatch (click to show or hide; right-click for colour
and remove), source, format, scale per division, reference line, an Axis tick
(at most two traces show a scale, one each side of the plot), a Values tick
(label its markers with their readings on the plot or chart), decimal places,
and a comment in the grid's last column, after the markers (kept with the
trace, written at the top of a snapshot's CSV; memory traces start with when
they were stored).

| Format | Source | Value |
|---|---|---|
| LOGMAG | S11, S21 | 20·log10\|Γ\| dB |
| RL (return loss) | S11 | −20·log10\|Γ\| dB |
| SWR | S11 | (1+\|Γ\|)/(1−\|Γ\|) |
| PHASE | S11, S21 | arg Γ, degrees |
| DELAY (group delay) | S11, S21 | −dφ/dω from neighbouring points, ns |
| R, X, \|Z\| | S11 | Z = 50·(1+Γ)/(1−Γ), Ω |
| Ls, Cs | S11 | Series L (nH) or C (pF) with the measured reactance; negative when the load is the other kind |
| LINEAR, REAL, IMAG | S11, S21 | \|Γ\|, Re Γ, Im Γ |
| SMITH | S11 | Γ on a Smith chart; reads as R + jX |
| POLAR | S11, S21 | Γ on a polar chart; reads as magnitude and angle. /div sets the outer circle |

The reference line is the grid line (0 bottom, 8 top) where the format's
reference value sits: 0 dB for LOGMAG, SWR 1, and so on.

## Memory traces

Store memory (Ctrl+M) keeps the current (averaged) sweep and adds a memory
trace for each shown trace: T1a, T2a… for the first store, T1b, T2b… for the
next. A memory keeps the raw S11 and S21, so its format and scale can be
changed like any trace's. It is drawn by frequency, so after a range change it
shows where it overlaps; its readings come from its point nearest each
marker's frequency. Memory traces are paler shades of the original (the shade
steps per store) and slightly thinner, and have no marker triangles; with Values
ticked, each reading gets a dot on the memory's line. They are excluded from
Search. Stored sweeps are kept in `memories.json` next to `bands.json`, and one
is deleted when the last trace using it is removed.

## Markers

- On the rectangular plot a marker is a small triangle on each live trace, with
  its number and frequency ("M1 28.000") in a row above the grid; clicking
  either selects it. On the Smith/polar chart it is a numbered flag. Marker
  lines optionally add a dashed line down the plot through each marker.
- Any number, each set by frequency: typed into its column, dragged on the
  plot or chart, or stepped with the arrow keys. Each sits on the nearest sweep
  point; one outside the sweep is shown as out of range until the sweep covers
  it again.
- **Relative to** another marker makes a delta marker: readings become
  differences (phase wraps to ±180°; Smith shows the impedance difference,
  polar the ratio and angle), and a Δf row appears.
- **Search** keeps a marker on a trace's minimum or maximum every sweep.
  Turning it off returns the marker to where it was; "Stop here" leaves it.
- Frequencies are shown to the resolution of the point spacing (28 MHz on a
  2 MHz grid, 7.086 MHz on a 2 kHz grid). Settings are shown as set, without
  trailing zeros.

## Sweep controls

| Control | Notes |
|---|---|
| Start, Stop, Centre, Span | Apply on Enter or leaving the box. A plain number below 100000 is MHz. Typing past the other end keeps the width |
| Range slider | Middle handle moves the sweep; edges widen or narrow it around its centre; the device follows while dragging (5 updates/s, superseded ones dropped). Its own range is set by the boxes at its ends and widens if the sweep leaves it |
| Points | 11, 51, 101, 201, 401 |
| IF bandwidth | 4000 to 10 Hz |
| Bands | IARU Region 1, 160 m to 70 cm, editable in `bands.json` (Sweep > Edit the band list); clicking the selected band goes back to the range before it |
| Back, Sweep > History | One entry per range (30 kept): range, points, IF bandwidth, the device's markers and the viewer's markers. A slider drag makes one entry |
| Average | 1–16 sweeps, vector average in the app; restarts when the sweep changes; repeated reads are skipped |
| Device > Calibration | Recall or save slots 0–6 on the device, each after a confirmation |
| Pause | Freezes the display; the device keeps sweeping |

Sweeps are held to 1.6 kHz – 2 GHz, what the device accepts.

## Snapshot

Saves `<label>_YYYYMMDD_HHMMSS` in a chosen folder: `_plot.png` (the charts),
`_window.png` (the whole window inside its frame),
`.csv` (each marker's frequency and readings as numbers) and optionally `.s2p`
(the whole sweep; S12 and S22 written as 0, as the NanoVNA does not measure
them). The File menu sets the folder and the .s2p option, and copies the
charts and grid, or the whole window, to the clipboard.

## Data flow

A worker thread owns the serial port and loops:

1. Run queued commands. Of several queued `sweep` changes only the newest is
   sent.
2. After any command, and every 2 s, read the sweep, bandwidth and device
   markers, and put back device markers a sweep change has moved.
3. Read `data 0` and `data 1` (and `frequencies` when the sweep changes)
   while the device keeps sweeping, and send the sweep to the UI.
4. Wait 150 ms; the device sweeps about 5 times a second at 4000 Hz.

The UI averages, works out each trace's values and updates the plot, chart and
grid.

## Device behaviour

Found on a NanoVNA-H4 with DiSlord firmware 1.2.14, and relied on above.

| Finding | Consequence |
|---|---|
| `scan`, `sweep` and `resume` re-apply the sweep, and each time can move every marker down a point (seen at 7.0–7.2 MHz, not at 7.0–7.3 or 144–146 MHz) | The viewer reads `data` instead of scanning, and sends `sweep` only when the user changes it |
| `scan` also pauses the device's own sweep | Not used |
| A `data` read while sweeping can mix points from two consecutive sweeps (22–45 of 101 points differed between reads 50 ms apart) | Accepted; the device's own screen does the same |
| Changing the sweep moves markers out of range to the nearest end | The viewer remembers each marker's frequency and restores it |
| Setting a marker makes it the active one; the active marker cannot be read | After a restore, the highest-numbered restored marker is active |
| `sweep` with a start or stop of 0 leaves it unchanged; below 1.6 kHz becomes 1.6 kHz; above 2 GHz becomes 2 GHz; above 4.29 GHz wraps | Sweeps are held to 1.6 kHz – 2 GHz |
| `bandwidth <Hz> Hz` sets it and replies with the new setting | Used as is |
| Sweep time grows with narrower IF bandwidth: 0.22 s at 4000 Hz, 0.45 s at 1000 Hz, 2.3 s at 100 Hz (101 points) | About 20 s at 10 Hz |
| Abandoning a command while the device is still sending (for example killing the program) left it unresponsive until power cycled | On quit, the command in progress is allowed to finish |
| `capture` back to back stalls the device's sweep | The grab app waits 0.2 s between captures |

## Screenshots

`docs/make_screenshots.py` retakes the README's screenshots in `docs/images`
from a live NanoVNA (both apps closed). It draws off screen with throwaway
settings, only reads from the device, and checks the device is unchanged.

## Not done

- Electrical delay and S21 offset are not applied to the readings (both were
  zero on the test device).
- Markers sit on sweep points; there is no interpolation between them.
- No auto-scaling of traces.
- Calibration recall and save have not been tried on a device.
- History keeps one entry per range, so marker moves on the same range cannot
  be undone with Back.
- Out of scope: running a calibration from the app, time-domain (TDR) views,
  sending traces and markers to the device, and NanoVNA models other than the
  H4 (the code should mostly work on others).

# NanoVNA-Grab

If you own a NanoVNA-H4, you'll know it's a remarkable little instrument with a
rather small screen. This project gives it a bigger home on your computer, in
two ways:

- **The screen grabber** (`nanovna_grab.py`) shows the NanoVNA's own screen in
  a window, live, so you can save or copy pictures of it. Handy for notes,
  emails and forum posts.
- **The viewer** (`nanovna_view.py`) goes further. It reads the measurements
  themselves and draws its own, much larger display, with Smith charts, any
  number of markers, and every marker's reading on every trace at once, which
  the NanoVNA's own screen can't do.

![The viewer, measuring an antenna from 10 to 210 MHz](docs/images/viewer.png)

Both were written for, and tested with, a NanoVNA-H4 running DiSlord's firmware
version 1.2.14.

**Contents:** [Getting started](#getting-started) ·
[The screen grabber](#the-screen-grabber) · [The viewer](#the-viewer) ·
[Tips and troubleshooting](#tips-and-troubleshooting)

---

## Getting started

### What you need

- A computer running Linux, Windows or macOS. Most of the testing was on Linux.
- Python 3, with two add-ons: **PyQt6**, which draws the windows, and
  **pyserial**, which talks to the NanoVNA over USB. Install both in one go from
  this folder:

      pip install -r requirements.txt

- A USB cable to the NanoVNA. Switch the NanoVNA on and plug it in, and either
  app will find it by itself. If one doesn't, name the port yourself, for
  example `python3 nanovna_view.py --port /dev/ttyACM0` (on Windows it will be
  something like `COM3`).

### On Linux: permission to use the USB port

If an app says "permission denied" when it tries to reach the NanoVNA, your user
account isn't yet allowed to use serial ports. Add yourself to the `dialout`
group, then log out and back in:

    sudo usermod -aG dialout $USER

### One app at a time

The NanoVNA can only talk to one program at a time. If two programs try at once,
they scramble each other's conversations, so both apps check first. If the port
is already in use (by the other app, or by a terminal program such as minicom),
the status bar at the bottom of the window says which program has it, and the
app waits until it's free.

---

## The screen grabber

    python3 nanovna_grab.py

![The screen grabber](docs/images/grab.png)

This shows exactly what's on the NanoVNA's screen, updated about one and a half
times a second. It can't go faster: while the NanoVNA is sending a picture it
can't measure, so the app leaves it short breaks to keep sweeping.

- **Capture** (or Ctrl+S) saves the current picture as a PNG file in the
  **Folder** shown. The file name starts with whatever you type in **Label**,
  followed by the date and time, so `dipole_20261204_175501.png` for a label of
  "dipole".
- **Pause** (Ctrl+P) freezes the picture so you can look at it properly.
- **Copy** (Ctrl+Shift+C) puts the picture on the clipboard, ready to paste
  into an email or document.
- **Remote touch:** tick this and clicking on the picture taps the NanoVNA's
  touchscreen at that spot. You can work the NanoVNA's menus from your desk.
  It's off by default, so a stray click can't change your settings. It does
  single taps only; dragging and long presses aren't possible.

---

## The viewer

    python3 nanovna_view.py

The first time you run it, the viewer copies the traces and markers you've set
up on the NanoVNA, so it starts off looking familiar. After that it remembers
its own settings, and changing things in the viewer doesn't change how the
NanoVNA's own screen is set up.

### A quick tour

![The viewer's main areas, numbered](docs/images/viewer-tour.png)

1. **Menus** for the things you won't need every minute: saving, history,
   calibration and help.
2. **The frequency range**: where the sweep starts and stops, how many points
   it measures, and how carefully (the IF bandwidth). Pause is at the end.
3. **Band buttons** jump straight to an amateur band. **Average** smooths out
   jittery readings.
4. **The range slider** lets you slide and stretch the frequency range with the
   mouse.
5. **The plot.** The measurements drawn against frequency.
6. **The Smith chart.** It only appears when a trace uses it.
7. **Buttons and switches** for traces and markers, and the **Snapshot** button
   for saving.
8. **The traces grid.** One row per trace (each line on the plot), with its
   settings on the left.
9. **The markers**, one column each. The top row holds the marker's frequency,
   and below it are its readings on every trace.

The status bar along the bottom says how many points each sweep has, how many
new sweeps arrive each second (about four, normally), and whether the NanoVNA
is connected.

### Choosing what to measure

![The frequency controls](docs/images/viewer-controls.png)

**Start, Stop, Centre and Span** are four ways of describing the same thing: the
range of frequencies being measured. Change whichever is handiest, and the
others follow. Type a number and press Enter, or click elsewhere. Plain numbers
are taken as MHz, so `7.1` means 7.1 MHz. You can also add a unit, as in
`7100k` or `7100000 Hz`. Escape puts back what was there. The NanoVNA can measure
from 1.6 kHz up to 2 GHz.

**Points** is how many frequencies are measured across the range. More points
show finer detail, but each sweep takes longer.

**IF bandwidth** is how long the NanoVNA spends on each frequency. Narrower
means cleaner, less noisy readings, but it's much slower: 101 points take about
0.2 seconds at 4000 Hz, 2.3 seconds at 100 Hz and around 20 seconds at 10 Hz.
4000 Hz is fine for most jobs.

**Band buttons** set the range to an amateur band (IARU Region 1 band edges).
The current band's button is highlighted. Click it again to go back to whatever
range you had before. You can change the list using **Sweep > Edit the band
list**; the buttons update as soon as you save the file.

**The range slider** is the quickest way to explore:

- Drag the **white middle handle** to slide the whole range up or down.
- Drag either **blue end handle** to widen or narrow the range around its
  middle.
- **Click anywhere on the bar** to centre the range there.

The NanoVNA follows as you drag. The boxes at each end of the slider set how far
the slider itself reaches, so for fine control on one band, set them close
together. The slider stretches by itself if the range goes outside it.

**Average** combines the last few sweeps (2 to 16) to steady jittery readings,
at the cost of responding more slowly to changes. It starts afresh whenever the
range changes.

**◀ Back** (Alt+Left) undoes your last change of range, and **Sweep > History**
lists recent ranges to jump back to. Each remembers the points, IF bandwidth and
markers that went with it. One slider drag counts as one change.

**Pause** (Ctrl+P) freezes the display so you can study it. The NanoVNA itself
carries on measuring.

### Traces: what the lines mean

A **trace** is one line on the plot. The NanoVNA measures two things, and every
trace is drawn from one of them:

- **S11** (the NanoVNA's CH0 port) is what *comes back* from whatever you've
  connected, such as an antenna. A perfect match absorbs everything, and
  nothing comes back.
- **S21** (from CH0 to CH1) is what *gets through* something connected between
  the two ports, such as a filter, attenuator or length of cable.

Each trace then shows its measurement in a chosen **format**. The ones you'll
probably use most:

| Format | What it tells you |
|---|---|
| **SWR** | How well an antenna is matched. 1.0 is perfect; under 1.5 is very good; under 2 is fine for most radios. |
| **RL** (return loss) | The same idea in decibels: how far below the signal the reflection is. Bigger is better; 20 dB is an SWR of about 1.2. |
| **LOGMAG** | Signal strength in dB. On S21 it shows a filter's passband or a cable's loss. |
| **R, X, \|Z\|** | The impedance: resistance (R), reactance (X: positive is inductive, negative is capacitive) and their combined size. |
| **SMITH** | Impedance on a Smith chart (below). |
| **PHASE** | The phase angle, in degrees. |
| **DELAY** | Group delay, in nanoseconds: how long a signal takes to pass through. |
| **Ls, Cs** | The inductance or capacitance that would have the same reactance. Handy for measuring coils and capacitors. |
| **POLAR** | The raw measurement plotted as a distance and angle from the centre. |
| **LINEAR, REAL, IMAG** | The raw measurement as plain numbers. |

#### The Smith chart

![A Smith chart](docs/images/viewer-smith.png)

A Smith chart packs a whole impedance sweep onto one circle. The centre is a
perfect 50 Ω match, the left edge is a short circuit and the right edge an open
circuit. Points in the top half are inductive and points in the bottom half are
capacitive. The labels give ohms: resistance along the middle line, and
reactance round the edge. The closer a trace stays to the centre, the better
the match. The markers' numbered flags show where each marker frequency lands.

#### Each trace's settings

Each row of the traces grid holds one trace's settings:

- **The coloured square** turns the trace on and off: it's filled when the trace
  is shown, and just an outline when hidden. **Right-click** it to change the
  colour or remove the trace. **Add trace** adds another.
- **Source** and **Format** choose what's measured and how it's shown.
- **/div** sets the scale: how much each grid square is worth, such as 10 dB or
  0.25 of SWR.
- **Ref line** moves the trace up or down. It's the grid line (0 at the bottom
  to 8 at the top) where the trace's reference value sits, such as 0 dB or an
  SWR of 1.
- **Axis**: tick it to show the trace's scale beside the plot. Two traces can
  have one, one on each side.
- **Decimals** sets how many decimal places the trace's readings show.

### Markers: reading exact values

![The traces and markers grid](docs/images/viewer-grid.png)

Markers pin down exact readings at chosen frequencies. Each marker has a
column in the grid: its frequency is at the top, and below are its readings on
every trace. Click **Add marker** to add one, then move it:

- **Type a frequency** into its box (in MHz, or with a unit).
- **On the plot or chart**, click its numbered flag to select it, then drag it,
  or nudge it one point at a time with the arrow keys. Click outside the plot,
  or press Escape, to let go.
- **Click its column** in the grid to select it. The selected marker's column is
  highlighted.

A marker sits on the nearest measured point, so its frequency is shown only as
precisely as the points are spaced. If you change the range so a marker falls
outside it, the marker says "out of range" and comes back when the range covers
it again.

Each marker's **▾** button has three more options:

![A marker's menu](docs/images/viewer-marker-menu.png)

- **Relative to** another marker shows this marker's readings as *differences*
  from that one, which is handy for comparing two frequencies. Its column then
  shows "Δ", and a **Δf** row gives the frequency gap.
- **Search** keeps the marker on a trace's lowest or highest point, every
  sweep. For example, "Min of T1" on an SWR trace follows the antenna's best
  match while you trim it. Set Search back to **None** and the marker returns to
  where it was before; choose **Stop here** to leave it where it found the
  minimum.
- **Remove marker** deletes it.

Three switches above the grid change how markers are drawn: **Plot values**
and **Chart values** label each marker with its reading on the plot or Smith
chart, and **Marker lines** draws a line through every marker with its frequency
along the top of the plot.

### Saving your work

Type a name in the **snapshot label** box and click **Snapshot** (Ctrl+S).
Three files are saved together, each starting with your label and the date and
time:

- **.png**: a picture of the plot, chart and grid, just as on screen.
- **.csv**: the markers' readings as numbers, which open in any spreadsheet.
- **.s2p**: every measured point of the sweep as a Touchstone file, which other
  radio and simulation programs can read. The NanoVNA measures only two of the
  four values this format holds; the other two are saved as zero, as other
  NanoVNA software does.

The **File** menu chooses the folder (normally `NanoVNA` in your Pictures
folder), turns the .s2p file on or off, opens the folder, and copies the
picture to the clipboard (Ctrl+Shift+C).

![The File menu](docs/images/viewer-menu-file.png)

### Calibration

Before measuring accurately, a NanoVNA is calibrated with known loads, and the
result can be stored in one of seven slots (0 to 6), along with the frequency
range and other settings. Calibrating is done on the NanoVNA itself; the viewer can
then switch between your saved slots:

- **Device > Calibration > Recall slot** loads a slot. This replaces the
  NanoVNA's current calibration, so if you've calibrated without saving, that
  calibration is lost. The viewer asks first.
- **Device > Calibration > Save to slot** stores the current calibration and
  settings in a slot, replacing whatever was there. The viewer asks first.

### Menus and keyboard shortcuts

| Keys | Does |
|---|---|
| Ctrl+S | Snapshot |
| Ctrl+Shift+C | Copy the display |
| Ctrl+P | Pause or resume the display |
| Alt+Left | Back to the previous range |
| Ctrl+Q | Quit |
| ← → | Move the selected marker one point (click the plot first) |
| Escape | Deselect the marker |

**Help > Keyboard and mouse** lists these in the app too.

---

## Tips and troubleshooting

**"Waiting for NanoVNA..." or "in use by..."** The app can't reach the
NanoVNA. Check it's switched on and plugged in, and that nothing else (the other
app, or a terminal program) has it open.

**The NanoVNA stops responding.** If the NanoVNA stops answering, even after the
apps are closed, switch it off and on again. It can happen if a program is
killed while the NanoVNA is still sending.

**Readings are noisy.** Try Average, or a narrower IF bandwidth. Narrowing the
IF bandwidth slows each sweep a lot, so try 1000 Hz before going lower.

**The NanoVNA's own markers.** The viewer's markers are separate from the four
on the NanoVNA. Changing the range from the viewer would normally knock the
NanoVNA's markers out of place, so the viewer puts them back for you once the
range covers their frequencies again. As a side effect, the last marker it
puts back becomes the NanoVNA's active marker.

**Readings differ slightly from the NanoVNA's screen.** If you've set
*electrical delay* or an *S21 offset* on the NanoVNA, the viewer doesn't apply
them yet, so its readings won't include them.

**Quitting takes a moment at narrow IF bandwidths.** When you close the viewer,
it lets the NanoVNA finish what it's sending, so the device isn't left stuck.
The window disappears straight away, though.

---

For the technically curious, [docs/viewer-spec.md](docs/viewer-spec.md)
describes how the viewer is built and the NanoVNA quirks it works around.

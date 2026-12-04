#!/usr/bin/env python3

import serial
from PIL import Image

PORT = "/dev/ttyACM0"

ser = serial.Serial(PORT, 115200, timeout=5)

ser.write(b"capture\r")

data = ser.read(307213)

# Reply is the echoed "capture\r\n", then the pixels, then the "ch> " prompt
raw = data[9:9 + 480 * 320 * 2]

pixels = []

for i in range(0, len(raw), 2):
    p = (raw[i] << 8) | raw[i + 1]

    r = ((p >> 11) & 0x1F) * 255 // 31
    g = ((p >> 5)  & 0x3F) * 255 // 63
    b = ( p        & 0x1F) * 255 // 31

    pixels.append((r, g, b))

img = Image.new("RGB", (480, 320))
img.putdata(pixels)
img.save("nanovna.png")

print("Saved nanovna.png")

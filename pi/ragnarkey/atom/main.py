# Ragnar key: the M5Stack AtomS3R as bigragnar's wardrive start/stop button.
#
# MicroPython on the AtomS3R (ESP32-S3, 0.85" 128x128 GC9107 LCD that is also
# the button). It talks to ragnar_key.py on the Pi over the USB serial port:
#
#   Atom -> Pi : "TOGGLE\n"      the screen was pressed
#   Pi -> Atom : "S <state>\n"   once a second; state is one of
#                G  wardriving, GPS fix   (green, happy)
#                Y  starting, or no fix   (yellow, searching)
#                R  stopped               (red, asleep)
#                E  Ragnar's API failed   (red, cross eyes)
#
# With no line from the Pi for LINK_TIMEOUT_MS the screen goes grey (no link).

import select
import sys
import time

from machine import SPI, Pin, SoftI2C

LINK_TIMEOUT_MS = 5000
PENDING_MS = 8000  # after a press, show "working" until the Pi reports a change

# --- Backlight: an LP5562 LED driver at 0x30 on the internal I2C bus ---------
_i2c = SoftI2C(scl=Pin(0), sda=Pin(45), freq=400000)


def _bl(reg, val):
    _i2c.writeto_mem(0x30, reg, bytes([val]))


def backlight_on():
    _bl(0x0D, 0xFF)  # reset
    time.sleep_ms(10)
    _bl(0x00, 0x40)  # chip enable
    time.sleep_ms(2)
    _bl(0x08, 0x01)  # internal clock
    _bl(0x70, 0x00)  # all channels driven from the I2C registers
    _bl(0x01, 0x00)
    for reg in (0x05, 0x06, 0x07, 0x0F):  # current
        _bl(reg, 0xFF)
    for reg in (0x02, 0x03, 0x04, 0x0E):  # PWM
        _bl(reg, 0xFF)


# --- Panel: GC9107 driven with a plain ST7789 init ----------------------------
_spi = SPI(2, baudrate=20_000_000, polarity=0, phase=0, sck=Pin(15), mosi=Pin(21), miso=None)
_cs = Pin(14, Pin.OUT, value=1)
_dc = Pin(42, Pin.OUT, value=0)
_rst = Pin(48, Pin.OUT, value=1)
OFX, OFY, W, H = 2, 1, 128, 128


def _cmd(c, data=None):
    _cs(0)
    _dc(0)
    _spi.write(bytes([c]))
    if data is not None:
        _dc(1)
        _spi.write(bytes(data))
    _cs(1)


def panel_init():
    _rst(0)
    time.sleep_ms(50)
    _rst(1)
    time.sleep_ms(150)
    _cmd(0x01)  # software reset
    time.sleep_ms(150)
    _cmd(0x11)  # sleep out
    time.sleep_ms(120)
    _cmd(0x3A, [0x55])  # RGB565
    _cmd(0x36, [0x08])  # MADCTL: BGR (red and blue were swapped at 0x00)
    _cmd(0x21)  # inversion on
    _cmd(0x13)  # normal mode
    _cmd(0x29)  # display on
    time.sleep_ms(20)


def rect(x, y, w, h, color):
    if w <= 0 or h <= 0:
        return
    x0, y0 = x + OFX, y + OFY
    x1, y1 = x0 + w - 1, y0 + h - 1
    _cmd(0x2A, [x0 >> 8, x0 & 0xFF, x1 >> 8, x1 & 0xFF])
    _cmd(0x2B, [y0 >> 8, y0 & 0xFF, y1 >> 8, y1 & 0xFF])
    _cmd(0x2C)
    line = bytes([color >> 8, color & 0xFF]) * w
    _cs(0)
    _dc(1)
    for _ in range(h):
        _spi.write(line)
    _cs(1)


def rgb(r, g, b):
    return ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)


GREEN = rgb(0, 200, 60)
YELLOW = rgb(255, 200, 0)
RED = rgb(220, 30, 30)
GREY = rgb(90, 90, 90)
INK = rgb(20, 20, 20)
HORN = rgb(245, 235, 210)
STEEL = rgb(60, 60, 70)

# --- Ragnar's face -------------------------------------------------------------
# Big, simple shapes: readable at arm's length in a moving car.


def _helmet():
    rect(28, 14, 72, 14, STEEL)  # helmet band
    rect(60, 6, 8, 22, STEEL)  # nose guard ridge
    # horns: stepped blocks curving up and out
    for i, (dx, dy) in enumerate(((0, 0), (-5, -4), (-9, -8), (-12, -12))):
        rect(20 + dx, 16 + dy, 10 - i, 8, HORN)
        rect(98 - dx + i, 16 + dy, 10 - i, 8, HORN)


def _eyes_happy():  # ^ ^
    for cx in (44, 84):
        rect(cx - 12, 52, 6, 6, INK)
        rect(cx - 7, 46, 6, 6, INK)
        rect(cx - 2, 42, 4, 6, INK)
        rect(cx + 1, 46, 6, 6, INK)
        rect(cx + 6, 52, 6, 6, INK)


def _eyes_open():  # o o
    for cx in (44, 84):
        rect(cx - 10, 40, 20, 20, INK)
        rect(cx - 5, 45, 10, 10, HORN)


def _eyes_shut():  # - -
    for cx in (44, 84):
        rect(cx - 12, 50, 24, 6, INK)


def _eyes_cross():  # x x
    for cx in (44, 84):
        for i in range(5):
            rect(cx - 10 + 4 * i, 40 + 4 * i, 5, 5, INK)
            rect(cx + 6 - 4 * i, 40 + 4 * i, 5, 5, INK)


def _mouth_smile():
    rect(36, 82, 8, 8, INK)
    rect(42, 90, 44, 8, INK)
    rect(84, 82, 8, 8, INK)


def _mouth_flat():
    rect(42, 88, 44, 8, INK)


def _mouth_small():
    rect(54, 90, 20, 6, INK)


def _beard(bg):
    # a braided beard: three short strands under the mouth
    for x in (46, 60, 74):
        rect(x, 104, 8, 18, HORN)
        rect(x + 2, 108, 4, 3, bg)
        rect(x + 2, 115, 4, 3, bg)


FACES = {
    "G": (GREEN, _eyes_happy, _mouth_smile),
    "Y": (YELLOW, _eyes_open, _mouth_flat),
    "R": (RED, _eyes_shut, _mouth_small),
    "E": (RED, _eyes_cross, _mouth_flat),
    "-": (GREY, _eyes_cross, _mouth_small),  # no link to the Pi
    "W": (YELLOW, _eyes_shut, _mouth_flat),  # pressed, waiting for the Pi
}


def draw(state):
    bg, eyes, mouth = FACES[state]
    rect(0, 0, W, H, bg)
    _helmet()
    eyes()
    mouth()
    _beard(bg)


# --- Main loop -----------------------------------------------------------------


def main():
    backlight_on()
    panel_init()
    button = Pin(41, Pin.IN, Pin.PULL_UP)
    poll = select.poll()
    poll.register(sys.stdin, select.POLLIN)

    shown = None
    reported = "-"
    last_line = time.ticks_ms() - LINK_TIMEOUT_MS
    pressed_at = None
    was_down = False
    buf = ""

    while True:
        now = time.ticks_ms()

        # button: act on the press edge, 30 ms debounce
        down = button.value() == 0
        if down and not was_down:
            time.sleep_ms(30)
            if button.value() == 0:
                sys.stdout.write("TOGGLE\n")
                pressed_at = now
        was_down = down

        # lines from the Pi
        while poll.poll(0):
            ch = sys.stdin.read(1)
            if ch == "\n":
                line, buf = buf.strip(), ""
                if line.startswith("S ") and line[2:3] in FACES:
                    new = line[2]
                    if pressed_at is not None and new != reported:
                        pressed_at = None  # the Pi saw the change
                    reported = new
                    last_line = now
            elif len(buf) < 32:
                buf += ch

        if time.ticks_diff(now, last_line) > LINK_TIMEOUT_MS:
            want = "-"
        elif pressed_at is not None and time.ticks_diff(now, pressed_at) < PENDING_MS:
            want = "W"
        else:
            pressed_at = None
            want = reported

        if want != shown:
            draw(want)
            shown = want
        time.sleep_ms(20)


main()

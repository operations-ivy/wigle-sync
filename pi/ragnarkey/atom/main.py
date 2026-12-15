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
#
# To save the battery the backlight runs at BRIGHT (80%) and the screen goes
# dark IDLE_MS after the last face change or press. A new face wakes it; a
# press while it is dark only wakes it, so the first press never starts or
# stops wardriving blind.

import select
import sys
import time

from machine import Pin
from machine import SoftI2C
from machine import SPI

LINK_TIMEOUT_MS = 10000
PENDING_MS = 8000  # after a press, show "working" until the Pi reports a change
IDLE_MS = 15000  # screen goes dark this long after the last change or press
BRIGHT = 0xCC  # backlight PWM, 80% of full (0xFF): dimmed by no more than 20%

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
    backlight(BRIGHT)


def backlight(level):
    for reg in (0x02, 0x03, 0x04, 0x0E):  # PWM
        _bl(reg, level)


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


# Ragnar's own e-paper frames, rendered on the status color as 128x128 RGB565
# (faces/*.raw, made by make_faces.py from Ragnar's resources/images).
FACES = {
    "G": "G",  # wardriving, GPS fix: goggles, green
    "Y": "Y",  # starting or no fix: eyes open, yellow
    "R": "R",  # stopped: smiling, red
    "E": "E",  # Ragnar's API failed: eyes open, red
    "-": "N",  # no link to the Pi: grey
    "W": "W",  # pressed, waiting for the Pi: tongue out, yellow
}


def draw(state):
    x0, y0, x1, y1 = OFX, OFY, OFX + W - 1, OFY + H - 1
    _cmd(0x2A, [x0 >> 8, x0 & 0xFF, x1 >> 8, x1 & 0xFF])
    _cmd(0x2B, [y0 >> 8, y0 & 0xFF, y1 >> 8, y1 & 0xFF])
    _cmd(0x2C)
    buf = bytearray(W * 2 * 8)
    _cs(0)
    _dc(1)
    with open("faces/%s.raw" % FACES[state], "rb") as f:
        while n := f.readinto(buf):
            _spi.write(memoryview(buf)[:n])
    _cs(1)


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
    awake_at = time.ticks_ms()
    dark = False

    while True:
        now = time.ticks_ms()

        # button: act on the press edge, 30 ms debounce
        down = button.value() == 0
        if down and not was_down:
            time.sleep_ms(30)
            if button.value() == 0:
                if not dark:  # a press on a dark screen only wakes it
                    sys.stdout.write("TOGGLE\n")
                    pressed_at = now
                awake_at = now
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
            awake_at = now

        idle = time.ticks_diff(now, awake_at) > IDLE_MS
        if idle != dark:
            if idle:
                backlight(0)
                _cmd(0x28)  # display off
            else:
                _cmd(0x29)  # display on
                backlight(BRIGHT)
            dark = idle
        time.sleep_ms(20)


main()

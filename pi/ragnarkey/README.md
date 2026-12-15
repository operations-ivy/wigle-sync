# Ragnar key

An M5Stack AtomS3R plugged into bigragnar's USB is its wardrive start/stop
button. Press the screen to toggle wardriving; the whole screen shows the
state as Ragnar's face:

| Screen | Means |
| --- | --- |
| Green, Ragnar in goggles | wardriving, GPS fix |
| Yellow, eyes open | starting, or wardriving without a GPS fix |
| Yellow, tongue out | pressed, start or stop under way |
| Red, smiling | stopped |
| Red, eyes open | Ragnar's API failed |
| Grey | no link to the Pi for 10 s (daemon not running, or unplugged) |

To save the battery the backlight runs at 80%, and the screen goes dark 15 s
after the last change or press. A new status wakes it. A press on a dark
screen only wakes it, so the first press never starts or stops wardriving
blind.

The pictures are Ragnar's own e-paper frames (`resources/images/status`),
rendered on the status color by `atom/make_faces.py` into `atom/faces/`.

- `atom/main.py`: MicroPython (v1.29, `ESP32_GENERIC_S3`) on the Atom. The
  GC9107 panel is set up by hand with a plain ST7789 init (offset 2,1,
  inversion on, BGR); the backlight is an LP5562 at 0x30 on I2C 45/0.
- `ragnar_key.py`: the Pi end. Reads `TOGGLE` from the Atom, calls Ragnar's
  `/api/wardriving/start|stop` (enabling wardriving first if it's off, and
  sending `wardriving_interfaces` so the 2.4/5 GHz split holds), and sends
  `S <face>` every second. Before a start it stops a WiFi Defense watch on
  `wlan1` (`RAGNAR_KEY_RECLAIM`): the watch's monitor vif pins that radio to
  one 2.4 GHz channel and the wardrive engine leaves it alone, so a
  forgotten watch costs the drive all its 5 GHz. A watch on `wlan2` stays. It finds the Atom by its Espressif
  `/dev/serial/by-id` link and holds DTR and RTS low (on the S3 they reset
  the chip). Ragnar's GPS probe and CYD bridge both skip Espressif ports.

Flash the Atom (stock MicroPython already on it) from the laptop:

    mpremote connect /dev/serial/by-id/usb-Espressif_* fs mkdir :faces + fs cp atom/faces/*.raw :faces/ + fs cp atom/main.py :main.py + reset

Install on the Pi:

    scp -r pi/ragnarkey ragnar@bigragnar.local:/tmp/
    ssh -t ragnar@bigragnar.local 'sudo bash /tmp/ragnarkey/setup-ragnar-key.sh'

Try it from the laptop with the Atom plugged in there:
`RAGNAR_URL=http://<bigragnar>:8000 python3 ragnar_key.py`.

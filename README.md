# wigle-sync
application to sync and upload wigle CSV files

Pulls finished `.wiglecsv` logs off the wardriving Raspberry Pi over SFTP,
uploads each to [wigle.net](https://wigle.net), then moves it into an
`uploaded/` directory on the Pi so it's never sent twice. Kismet's `.kismet`
databases are moved into `uploaded/` too, without being downloaded or sent.

Each run is a one-shot sync, designed to run as a Kubernetes `CronJob`:

- **Pi unreachable** (out driving, powered off): logs it and exits 0.
- **File modified within `MIN_FILE_AGE_SECONDS`**: assumed still open by Kismet, left for a later run.
- **Upload fails**: the file stays in place on the Pi, is retried next run, and the job exits 1.
- **Only `.wiglecsv` is uploaded** (`UPLOAD_EXTENSIONS`). Until 2026-10-10 the `.kismet` databases were uploaded too, tar.gz'd, and WiGLE recorded zero networks from every one (57 in a row, some over 100 MB); the same session's `.wiglecsv` already carries every network. The `.kismet` files (with any `-journal`) are archived on the Pi as a local record and counted as `files_archived_kept`.
- **The format check comes first** (`wiglecsv.py`, its rules in `wiglecsv_rules.py`): before any other step reads a downloaded `.wiglecsv`, it has to be WiGLE's CSV in shape and believable in content. Each rule is one line in a table there; to hold files to something new, add one. That means a `WigleWifi-1.x` pre-header, every required column, and on every row the right width, a known `Type`, a well-formed MAC, a `FirstSeen` that's a real UTC time, a position on the globe, and numbers where numbers go. Only the content is judged, never the name, so Kismet, Ragnar or any other writer is held to the same rules. A file that fails is left on the Pi, unprocessed and unarchived, with an error naming the lines and what's wrong but never a value (`wigle_sync_files_rejected`). A check that breaks refuses the file too. The one thing forgiven is the end of a write cut short (power pulled mid-drive leaves NUL padding or a half line): those last lines are left out of the upload. One known quirk is put right rather than refused: Kismet 2026-10-R1 names `RCOIs` and `MfgrId` in its header but leaves them out of its Wi-Fi rows, so the sync puts them back, blank, before anything else reads the file or WiGLE gets it. The check also gives the drive's capture time (the earliest `FirstSeen`), which goes in the ledger with the upload and is the console's Captured column.
- **Empty sessions**: header-only `.wiglecsv` and 0-byte files are archived without uploading.
- **Sessions that never moved** (#26): when every GPS fix in a `.wiglecsv` is within 150 m of their median, the Pi was booted at home (or parked) and switched off before `kismet-home-stop` could remove the session. It's archived without uploading (`wigle_sync_files_archived_stationary`), whatever state the Pi was left in.
- **Already uploaded** (#21): each run reads the ledger, a compacted Kafka topic (`wigle-sync.files`, `ledger.py`) keyed by the SHA-256 of each `.wiglecsv`, and archives a file it already holds as uploaded without sending it again, even under another name or after `uploaded/` was wiped. Each upload is recorded before the file is archived. With Kafka unset (`KAFKA_BOOTSTRAP`) or unreachable, the run goes by `uploaded/` alone and logs a warning.
- **Surveillance and tracking devices** (`detect.py`, #35): before upload, each `.wiglecsv` is checked for Flock Safety devices (high, #85: Flock's IEEE OUI `B4:1E:52`, a camera's setup SSID `Flock-` + 6 hex or `Flock Camera net`, the battery packs' Bluetooth names `FS Ext Battery` and `Penguin-` + 10 digits; the signatures the open-source flock-you detectors and Ryan O'Horo's write-up agree on, nothing from Flock. The cameras upload over LTE, so most are silent and a zero proves nothing. Name substrings and the camera radios' Liteon OUIs match ordinary devices on our own drives, so they don't count), Flock Raven gunshot detectors (two of the Bluetooth services 0x3100-0x3500, medium), ShotSpotter sensors (IEEE OUI `D4:11:D6`, high), Axon devices (Axon's IEEE OUI in a globally administered address, high), Flipper Zeros (Bluetooth name, high) and Bluetooth serial modules as used in card skimmers (low: logged, never alerted). Only counts per kind leave it: a "Surveillance devices on this drive" log line, `wigle_sync_last_sync_detections{kind,confidence}` on the Pushgateway, and wigle-console's `/api/status` `detections`. The console's after-action report (below) lists each one in full, by choice. Trackers (AirTags, SmartTags, Tile) need the advert data only the `.kismet` has, which isn't downloaded; that's a later step.
- **Compression**: files are tar.gz'd before upload (WiGLE's limit is 180 MiB).
- **Follows me** (`follows.py`, #83): each synced drive's Bluetooth and BLE devices with a maker-assigned address (random ones, like most phones and AirTags, can't be followed) go to the Kafka topic `wigle-sync.sightings`, one record per device per drive. After the uploads, the sync checks the whole history: a device heard on 3 or more separate trips (sessions within 2 hours of each other are one trip), at places 2 km or more apart, more than 1 km from home, is a candidate. The list goes to `wigle-sync.follows` for the console's FOLLOWS ME panel, and the addresses to `follows.txt` in the Pi's log dir for LED2. Home is `FOLLOWS_HOME` (`lat,lon`, in the Secret) or else the median of where drives start; the user's own devices go on `FOLLOWS_ALLOW` (in the Secret), and the Pi's own radios never count. `sync.py --backfill-sightings` publishes the drives already archived on the Pi. Logs and metrics get counts only (`wigle_sync_sightings_published`, `wigle_sync_follows_candidates`).

## Architecture

**Sync data flow.** The hourly CronJob pulls finished Kismet sessions off the
Pi and pushes them to WiGLE. Numbers follow one run.

```text
  brick69 (Raspberry Pi)                       k3s cluster, namespace "wigle"
 +--------------------------------+          +-----------------------------------+
 | Kismet                         |          | CronJob wigle-sync     0 * * * *  |
 |   | writes                     |  [1] TCP |                                   |
 |   v                            |<---------| 1. probe :22 (away? exit in ~3s)  |
 | /var/log/kismet/               |   probe  | 2. list sessions quiet > 5 min    |
 |   Kismet-<ts>.kismet           |          |    (aged by the Pi's own clock)   |
 |   Kismet-<ts>.kismet-journal   | [2] SFTP | 3. download, roll back journal,   |
 |   Kismet-<ts>.wiglecsv         |<-------->|    tar.gz                         |
 |   uploaded/  <-- [4] archive   |          | 4. upload, then archive on Pi     |
 |                                |          |                                   |
 | sshd: wigle-sync (SFTP only)   |          +-----------------+-----------------+
 +--------------------------------+                            |
                                                               | [3] POST /file/upload
                                                               v
                                             +-----------------------------------+
                                             | wigle.net API                     |
                                             |   upload queue -> processed       |
                                             +-----------------------------------+
```

- **[1]** The Pi is usually out driving, so a bare TCP probe runs first and an
  unreachable Pi is a clean exit, not a failure.
- **[2]** A session is only ready once *all* its files have been quiet for 5
  minutes by the Pi's clock. The Pi has no RTC, and a parked session's
  `.wiglecsv` can sit idle at its header while the `.kismet` is still live.
- **[3]** A failed upload leaves the file in place for the next run. If WiGLE
  can't be reached at all (the home internet is down), the run stops trying,
  counts the remaining files as *deferred* rather than failed, and exits
  cleanly: the internet dropping is not a wigle-sync fault.
- **[4]** Archiving is what stops a session from being uploaded twice.

**Observability and the console.**

```text
 CronJob wigle-sync
   |-- stdout JSON logs --> promtail -------> Loki --------+
   |-- OTLP spans --------> otel-collector -> Tempo -------+--> Grafana "WiGLE Sync"
   '-- push run metrics --> Pushgateway ----> Prometheus --+    (logs <-> traces via trace_id)
                                              ^
                      kube-state-metrics -----'  (CronJob next/last run, failed jobs)

 browser --> Traefik Ingress (wigle.brick...) --> wigle-console (Flask)
                                                 |-- PromQL --> Prometheus  run metrics, schedule
                                                 |-- LogQL ---> Loki        96h runs, faults
                                                 |-- HTTPS ---> wigle.net   rank + upload queue (cached)
                                                 '-- TCP :22 -> brick69     is the Pi home right now?

 SealedSecret --> Secret wigle-sync-secrets --+--> CronJob        WiGLE creds, SSH key, Pi host key
                                              '--> wigle-console  WiGLE creds
```

## Setup

```bash
cp .env.template .env   # then fill in
```

### Pi side (one time)

The Pis are in `PI_HOSTS` (#88), synced in turn each run: `brick69` at
192.168.1.208 (static DHCP lease) and the handheld `bigragnar` at
192.168.1.230 (scootypuffsr until it was reflashed with Ragnar: see "A Ragnar
box" below). Each Pi answers on its own in the console's HUD and in the
`wigle_sync_pi_host_*` gauges (labelled `pi`); the run's other metrics are
summed over every Pi. Kismet logs to `/var/log/kismet`. It has two Wi-Fi radios, named by udev `.link` files that match
the USB chip rather than a MAC, so swapping a dongle keeps its name:

| Name | Radio | Job |
| --- | --- | --- |
| `wlan_host` | onboard (`brcmfmac`) | Joins home wifi; wigle-sync reaches the Pi through it |
| `wlan_mon0` | RTL8821CU (`0bda:c811`) or TP-Link Archer T2U Nano (RTL8811AU, `2357:011e`, `rtw88_8821au`): one of them | Kismet's capture source (5 GHz with `WIFI_SPLIT=1`) |
| `wlan_mon1` | RTL8188EUS (`0bda:8179`), only with `WIFI_SPLIT=1` | Kismet's 2.4 GHz capture source |

Kismet also captures from Bluetooth (`hci0`), so BT and BLE devices go into the
`.wiglecsv` alongside Wi-Fi. `hci0` is the onboard chip (`BT_ONBOARD=1`, the
default on a zero2w; brick69 since 2026-11-21, when its UB500 dongle came out)
or a USB dongle with the onboard one off (`dtoverlay=disable-bt`, added by
`bootstrap.sh`), so the dongle is always `hci0`. The onboard chip shares its
antenna with `wlan_host`. `bootstrap.sh` unblocks the adapter if it comes up
soft-blocked and checks that `hci0` is the one chosen; `pi_bt_dongle` (1 for a
dongle, 0 onboard) says which on the brick69 dashboard.

**Two capture radios, one per band** (`WIFI_SPLIT=1` in `/etc/default/kismet-pi`,
the user, 2026-11-20): a 2.4 GHz dongle as `wlan_mon1` takes 2.4 GHz and
`wlan_mon0` keeps to 5 GHz, so each channel is heard about twice as often on
the move as with one radio hopping both bands. `bootstrap.sh` installs Kismet's
Wi-Fi sources as `/etc/kismet/kismet_wifi.conf` (`pi/kismet/wifi-split.conf`;
`wifi-one.conf` without the setting) and checks `wlan_mon1`. A new `.link`
only renames a radio once it's re-plugged or the Pi reboots. Another 2.4 GHz
model needs its own `.link` beside `10-wlan_mon1.link`, or, for a model that
another rule already names `wlan_mon0`, `WIFI_MON1_USB` (its `vendor:product`):
`bootstrap.sh` writes `05-wlan_mon1-local.link`, which sorts first and wins. On
brick69 (2026-11-21) the RTL8821CU, with its external antenna, is `wlan_mon0` on
5 GHz and the T2U Nano `wlan_mon1` on 2.4 GHz. On the e-ink screen
a radio that isn't ok shows by band (`2G ERR`, `5G OFF`).

The Pi Zero 2 W handheld (the `zero2w` profile) uses its **onboard** Bluetooth
as `hci0` instead, with no dongle: `bootstrap.sh` leaves `disable-bt` out (and
takes it out if an earlier run added it) and checks that `hci0` is the onboard
chip (`hci_uart_bcm`). Kismet's source keeps the name `usb_bt`, and
`pi_bt_dongle` is 0 there. Its Wi-Fi capture stays on the USB dongle: the
onboard radio is 2.4 GHz only (and needs nexmon for monitor mode).

### Status LEDs

Three DIYables RGB LED modules sit on the header, stacked LED1 (top) to LED3;
`pi/leds/setup-leds.sh` (run by `bootstrap.sh`) sets them up.

| LED | Shows | R/G/B pins (BCM) |
| --- | --- | --- |
| LED1 | The onboard LEDs, which the case hides: red while powered, green on SD activity (red off for that moment). Kernel `gpio-led` overlays with the `actpwr` and `mmc0` triggers. | 16/20/21 |
| LED2 | Red and white, a second each, while Kismet heard a Flock Safety device, a Flock Raven, a ShotSpotter sensor or an Axon device in the last minute (`detect.py`'s rules, given Kismet's Bluetooth services and company ID too: a Penguin battery's bare 10-digit name counts with Flock's company ID `0x09C8`); blue and white while it heard a follows-me candidate (an address in `follows.txt`, #83); off otherwise, including at home with Kismet stopped. The red and white wins when both are near. | 5/6/13 |
| LED3 | How hot the Pi is: **green** cool (as after a boot), **yellow** warm (5-minute average 55 °C or more), **orange** running hot (average 65 °C or more; a brief dip doesn't clear it), **flashing red** at 75 °C or more right now, close to the firmware's hard throttle at 80 °C. A Pi 3B+ slows its CPU from 60 °C. A level clears 2 °C under its threshold. Red and green mix on the kernel's software PWM (`pwm-gpio` overlays); blue is unused. | 17/27/22 |

LED2 and LED3 are `status-leds.service`, asking Kismet's REST API and reading the temperature every 3 seconds. To check the colours on the LEDs themselves, `sudo python3 /usr/local/lib/wigle-leds/status-leds.py --test` shows LED3 green, yellow, orange and red, then LED2's alert and its follows-me alert, 5 seconds each (it stops the service while it runs and starts it again). Kismet's web login is
set by the setup script to a random password, kept only on the Pi in
`~/.kismet/kismet_httpd.conf` (user `wigle`); before that, whoever reached
port 2501 first could choose it.

### The dashboard on brick69's touchscreen

A 5" HDMI touchscreen (EDID name `MPI5008`, 800x480, 2027-01-01) shows the drive
as it happens, in neon: Wi-Fi is cyan and Bluetooth magenta; green, amber and red
only ever mean good, careful and trouble. `HDMI_DISPLAY=1` in `/etc/default/kismet-pi` has `bootstrap.sh` run `pi/display/setup-display.sh`.

| Page | Shows |
| --- | --- |
| GLANCE | The one on show while driving: a band that's green when all is well, amber without a fix and red for an alert or a fault; Wi-Fi and Bluetooth counts; a switch each, green or red, for the GPS (a fix), Kismet (answering), Wi-Fi (both radios capturing) and power (no under-voltage, battery over 20 %). They only show; a tap anywhere opens the rest |
| DRIVE | Wi-Fi and Bluetooth devices this Kismet run, the GPS fix, speed, new devices per minute for 30 minutes, each radio's packets a second, and one line: an alert (LED2's kinds, and follows-me), else what's wrong, else the newest network |
| NEARBY | Everything heard in the last minute, newest or strongest first: band, channel, security, signal |
| a device (tap its row on NEARBY) | Its signal second by second for a minute, address, maker, channel, packets, Kismet's alerts about it. **HUNT** locks the band's radio to its channel until you leave the page |
| CHANNELS | Packets in the last minute and networks heard, by channel, per band |
| RADIOS | Each Kismet source: hopping or locked, packets, drops, its error; PAUSE, RESUME, REOPEN, HOP, and **CONNECT** for one plugged in after Kismet started (Kismet skips those, and captures without them) |
| ALERTS | Kismet's own intrusion alerts for the last hour (its `WARDRIVING` startup notice left out) and its log |
| SKY | The satellites where they are in the sky, filled when used in the fix; heading, altitude, HDOP |
| SYSTEM | Temperature, battery, power, memory, the card's free space, the clock; Kismet's version and memory, this log's size, sessions waiting for the sync |

The details go back to GLANCE after 30 seconds untouched at 8 mph or more, unless
a hunt is on. Tap the bottom row for a page; DRIVE's bottom line opens the page that explains
it. Parked at home with Kismet stopped and untouched for 10 minutes, it shows a
dim clock until a tap or the next drive.

- **Kismet's API** (`drive_data.py`; on localhost, with the `wigle` login) gives
  all of it but the GPS and the Pi's own numbers. Two things it lets through that
  the dashboard doesn't: `set_channel` takes a channel that doesn't exist, and
  `add_source` adds a source it already has a second time.
- A hunt's radio hears only that channel. Leaving the page, or stopping the
  service, sets it hopping again; after a crash the next start does.
- **The picture** needs no driver: the panel gives its one mode over HDMI.
- **Touch** is an XPT2046 on the header (SPI0 CS1, pen on GPIO25), with the
  kernel's own `ads7846` overlay. Don't run the vendor's `LCD-show`: it replaces
  the whole `config.txt`, the LEDs' and the PiSugar's lines with it. Its
  calibration is on lines of its own there: the firmware cuts a line at 98
  characters.
- A black screen with the service running: SDL must use `opengles2` (set in the
  unit). Its default renderer sends a black picture on this GPU, without an error.
- `drive-display.service` draws with pygame over KMS/DRM, as `zaphod`: no
  desktop or browser. Its journal says when Kismet comes and goes and where taps
  land, never what was heard.
- `python3 drive-display.py --demo <folder>` draws every page from made-up data.

### The phone AP

Away from home, the onboard radio (`wlan_host`) becomes a phone AP, so Kismet's
web UI is on the phone at `http://192.168.50.1:2501` (the user, 2026-11-21; it
was an RTL8188EUS running hostapd until 2026-10-15). `KISMET_AP_SSID` and
`KISMET_AP_PSK` in `/etc/default/kismet-pi` turn it on (the old AP's `AP_SSID`
and `AP_PASSPHRASE` count too); `pi/ap/setup-ap.sh`
(run by `bootstrap.sh`) makes NetworkManager's `kismet-ap` profile (WPA2, 5 GHz
channel 149 by default, DHCP for the phone) and starts `kismet-ap-switch`:

- **Leaving:** off home Wi-Fi for 2 minutes (left home, or booted away), the
  AP comes up. Kismet keeps running as before (`kismet-left-home`).
- **Coming home:** an AP can't look for home Wi-Fi, so Kismet's capture radios
  do: home heard at -70 dBm or stronger on two checks 20 s apart takes the AP
  down, and NetworkManager rejoins home (then Kismet stops 15 minutes later,
  as ever). If home isn't back within 90 s, the AP returns and home isn't
  tried again for 10 minutes. Kismet not answering for 3 minutes (stopped, say)
  counts as maybe home too, so the AP never strands the Pi at home.
- **Not on WiGLE:** the AP travels with the car, so its address is written to
  `own-radios.txt` in the log dir, and wigle-sync leaves those rows out of
  every upload.

At home Kismet's UI is on the home Wi-Fi at port 2501. Emptying
`KISMET_AP_SSID` removes the profile, the switch and `own-radios.txt`.
`bootstrap.sh` still removes what the old AP left on a Pi that had it (its
units and config, hostapd, and the patched `realtek-rtl8188eus` DKMS driver).

GPS is a u-blox 7 on USB, read through gpsd. Once home wifi has been up for 15
minutes, a NetworkManager dispatcher script stops Kismet, and deletes the session
if the Pi never left home (a boot in the driveway shouldn't upload the home
network). Leaving home means 2 minutes off home wifi (`kismet-left-home`): a
shorter drop at home is a blip and changes nothing, so it neither keeps a
boot-at-home session nor re-arms a stop someone cancelled by hand.

The Pi is switched off by pulling its power, and once (2026-10-08) that left the
home Wi-Fi profile empty, so it never rejoined home Wi-Fi (#25).
`wifi-profile-guard.service` runs before NetworkManager on every boot: it puts
back a profile that's missing or empty (or NUL-filled) from the last good copy
in `/var/lib/wifi-profile-guard` (root only, never leaves the Pi), saves a good
profile as the new copy atomically, moves empty netplan files aside, and
reloads NetworkManager if it's somehow already running.

Uploaded sessions stay in `/var/log/kismet/uploaded/`: the `.kismet` databases
are never sent to WiGLE, so that's their only copy. They go only when the SD
card needs the room (#24): `kismet-prune-uploaded.timer` checks hourly and,
while under 4 GiB is free, removes the oldest session there (by name, which is
its start time).

`pi/bootstrap.sh` builds all of this on a fresh Raspberry Pi OS (or Kali) install
and is safe to re-run. Kismet comes from Kismet's own apt repo on Raspberry Pi OS.
The home SSID lives only on the Pi, in `/etc/default/kismet-pi`
(start from `pi/kismet-pi.env.example`):

```bash
scp -r pi zaphod@brick69:/tmp/wigle-pi
ssh zaphod@brick69 'sudo install -m 600 /tmp/wigle-pi/kismet-pi.env.example /etc/default/kismet-pi'
ssh -t zaphod@brick69 'sudoedit /etc/default/kismet-pi'
ssh zaphod@brick69 'sudo bash /tmp/wigle-pi/bootstrap.sh'
```

It ends with checks (radio names, monitor mode, the Bluetooth dongle as `hci0`,
gpsd) and exits 1 if any fail.

When replacing the Pi, copy `/etc/ssh/ssh_host_*` from the old one to keep the
host key pinned in `known_hosts` below, and `~/.kismet/kismet_httpd.conf` to keep
the Kismet UI login.

The app connects as a dedicated `wigle-sync` user that can only use SFTP, and
whose only access is an ACL on that log dir. `pi/setup-pi-user.sh` sets this up
(bootstrap runs it when `WIGLE_SYNC_PUBKEY` is set) and is safe to re-run:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/wigle_sync_ed25519 -N "" -C wigle-sync
ssh zaphod@brick69 "sudo bash -s -- '$(cat ~/.ssh/wigle_sync_ed25519.pub)'" < pi/setup-pi-user.sh
ssh-keyscan -t ed25519 brick69 | sed "s/^brick69 /brick69,192.168.1.208 /" > known_hosts   # pins the Pi's host key, by name and address
ssh-keyscan -t ed25519 bigragnar | sed "s/^bigragnar /bigragnar,192.168.1.230 /" >> known_hosts   # and each other Pi's
```

### A Ragnar box (bigragnar)

[Ragnar](https://github.com/PierreGode/Ragnar) has no Kismet: it keeps each
wardrive as a SQLite session and builds its WiGLE CSV only when its web API is
asked. `pi/ragnarexport` asks: `ragnar-export.timer` writes each finished
session, once, to `/var/log/wardrive/Ragnar-<start>.wiglecsv` (the live one
waits; one cut off by power loss counts as finished). The start is the first
sighting's time, not the session id's, which is wrong when the Pi's clock was
behind as the drive began. wigle-sync collects
it from there like a Kismet log: `PI_REMOTE_DIRS="bigragnar=/var/log/wardrive"`,
archived to `/var/log/wardrive/uploaded`. Ragnar's own uploads stay off: each
exporter run turns off its wardrive auto-upload (WiGLE, WDGWars, Wardrift), its
ADS-B uploads and Pushover, and clears their credentials, if any came back on
(its web UI has no login), and the installer points those services' hosts at
`0.0.0.0` in `/etc/hosts`. Otherwise a drive would go up twice, unfiltered. The installer also makes the
`wigle-sync` user (`setup-pi-user.sh` with `LOG_DIR`):

```bash
scp -r pi/ragnarexport pi/setup-pi-user.sh ragnar@bigragnar.local:/tmp/
ssh -t ragnar@bigragnar.local "sudo bash /tmp/ragnarexport/setup-ragnar-export.sh '$(cat ~/.ssh/wigle_sync_ed25519.pub)'"
```

### Friendly networks

The house's and the neighbours' networks are never uploaded, from any Pi: rows
whose MAC or exact SSID is on the list are dropped from each `.wiglecsv` before
upload, with the Pi's own radios. The list is private, so it is **never in any
git repo, sealed or not**: it lives only in the Secret `wigle-sync-friendly`,
made by hand from a YAML file with `macs:` and `ssids:` lists, mounted as
`FRIENDLY_NETWORKS_PATH`. The CronJob needs it: without it no run starts.
Put an SSID on the list only when the name is one household's; a common one
(a hotspot chain's, a default) would drop it everywhere, so list those by MAC.

```bash
kubectl -n wigle create secret generic wigle-sync-friendly \
  --from-file=friendly-networks.yaml=<your copy> --dry-run=client -o yaml | kubectl apply -f -
```

WiGLE rejects uploads over 180 MiB, and Kismet can't rotate `.kismet` logs by
size (only pcapng, via `pcapng_log_max_mb`). `kismet-size-watch.timer` checks the
log Kismet has open every 5 minutes and restarts Kismet once it passes 150 MiB, which
starts a new log. Change the cap with `KISMET_MAX_MB` in
`pi/kismet-size-watch.service`. To install, or reinstall after a change:

```bash
scp pi/kismet-size-watch.* pi/setup-kismet-size-watch.sh zaphod@brick69:/tmp/
ssh zaphod@brick69 'sudo bash /tmp/setup-kismet-size-watch.sh'
```

### A Pi Zero 2 W handheld

The same host can be built on a Raspberry Pi Zero 2 W with a PiSugar 2
battery and a Waveshare 2.13" e-ink display (pwnagotchi hardware), for #65.
`bootstrap.sh` picks the board profile from `/proc/device-tree/model`
(`pi/zero2w/pi-profile`; `PI_PROFILE` in `/etc/default/kismet-pi` overrides
it). On brick69's Pi 3B+ the profile is `default` and nothing below runs.

- **`zero2w` profile** (`pi/zero2w/setup-zero2w.sh`), for 512 MB: swap in
  zram only, never a swap file on the SD card (Raspberry Pi OS's `rpi-swap`
  set to zram, or `systemd-zram-generator`); headless (no KMS driver,
  `gpu_mem=16`); Kismet's device tracker capped
  (`pi/zero2w/kismet_lowmem.conf`: devices unheard for 10 minutes are
  dropped from memory, not from the logs; `kismet_site.conf` includes it
  only when present); a soft heap limit for vmagent and node-exporter, and
  the OOM killer told to take them before Kismet. The RGB status LEDs
  aren't built: the display's reset pin is LED3's GPIO17.
- **One USB port.** The Zero 2 W's only data port is its micro-USB OTG port,
  so the Wi-Fi, Bluetooth and GPS dongles go through a hub, and the port must
  be a USB host (a pwnagotchi image sets it up as a USB gadget for its
  tether; a fresh Raspberry Pi OS doesn't). With the hub there, there's no
  USB tether: reach the Pi over the home Wi-Fi as usual.
- **`EINK=1`**: `eink-status.service` (`pi/eink/`) draws pwnagotchi's
  screen (the user, 2026-12-01): its waveshare2 layout, fonts (DejaVu Sans
  Mono), stock faces and voice, each slot given a wardriving meaning. Top
  bar: `GPS` (gpsd's fix, in pwnagotchi's `CH`), `APS` (Wi-Fi devices heard
  in the last minute, and all this Kismet run), the clock, and `UP` (uptime).
  The hostname with pwnagotchi's `>`, the face, and the status beside it
  saying what the face means and anything wrong with what wardriving needs
  (Kismet down, a capture source in error, off, or missing: in Kismet's
  config but not reported, a radio unplugged; a low battery). At home only
  the battery counts: there it syncs, often without its USB hub, so the face
  is upload or sleep. The friend row is Bluetooth, with pwnagotchi's signal bars. Bottom
  bar: `SAT` (satellites in the fix, and seen, in `PWND`'s place), `BAT`
  (the PiSugar, `+` charging), and the mode, `WARD` or `HOME`. One face per
  meaning (the wait for a fix reads left to right; broken, sad, demotivated,
  sleep, upload...; `pi/eink/eink-status.py`, `emotion()`). It asks the
  same places pi-metrics does (Kismet's REST API, gpsd, `on-home-wifi`) and
  redraws only when the screen changes: a partial refresh at most every
  30 s, a full one after 30 partial ones or 30 minutes, so the panel neither
  wears nor ghosts. Its last screen, left on the panel while the Pi is off,
  keeps the last readings and says why it stopped (mode `OFF`). Waveshare's
  Python driver is fetched by `setup-eink.sh` at a pinned commit, checked by
  SHA-256.
- **`PISUGAR=1`** (`pi/pisugar/`): PiSugar's own `pisugar-server` (pinned
  release, checked by SHA-256) owns the board's I2C chips and listens on its
  Unix socket only (its packaged defaults also open a web UI and a TCP API
  on every interface). `pisugar-watch.service` asks it every 30 s:
  `pi_battery_percent`, `pi_battery_volts`, `pi_battery_charging` and
  `pi_pisugar_up` (1 only while battery readings come back: pisugar-server
  answers even when the board's I2C pins don't touch) go to node-exporter's
  textfile directory (and so through
  vmagent), and after 4 polls in a row at or under 10 % (or 3.5 V) with
  nothing charging it, it powers the Pi off cleanly. pisugar-server's own
  safe shutdown is set at 5 % as a backstop, and `pisugar-poweroff` cuts the
  battery's output at the end of a shutdown, so a halted Pi and its dongles
  don't run it flat. The PiSugar's RTC is the clock's fallback:
  `pisugar-rtc-load.service` sets the clock from it at boot when it's ahead
  of fake-hwclock's saved time (before chrony and Kismet), and once chrony
  has the real time it's written back hourly. Its journal output is capped
  at 30 lines per 10 minutes: with the board's I2C unreachable it logs three
  lines a second, which rotated the whole 64 MB journal every 40 minutes.

Their settings (panel model `epd2in13_V2`/`V3`/`V4`, refresh cadence,
shutdown thresholds, the PiSugar 2's LED variant) are in
`/etc/wigle-pi/handheld.yaml`, installed from `pi/handheld.example.yaml`
when missing. The software is built and unit tested; the bench prototype
(power under load, memory with all three Kismet sources) is still to come.

## Running

```bash
poetry install
poetry run pre-commit install

poetry run python sync.py --check-auth   # verify WiGLE credentials
poetry run python sync.py --dry-run      # list what would be uploaded
poetry run python sync.py                # sync

poetry run pytest
```

Besides the unit tests, two files run the real thing end to end. In
`tests/test_functional_sync.py`, `sync.run()` talks to `tests/fake_pi.py`: a
real SSH/SFTP server (paramiko's server side) that only accepts one key and
has a pinned host key, serving a temp directory, plus a stub WiGLE that
records uploads. It covers a drive (only the `.wiglecsv` uploaded, the
`.kismet` and empty sessions archived, a still-open file left), a rejected
upload, WiGLE unreachable, a changed host key, the Pi away, a `.kismet`
cut off mid-write (uploaded rolled back, with its `-journal` archived beside
it), and the run's push read back the way Prometheus reads the Pushgateway. In
`tests/test_functional_console.py`, the console app with its background
threads runs against one stub playing Prometheus, Loki and WiGLE (which, like
WiGLE, answers 406 to a KML request that asks for JSON).

After a console deploy, `scripts/smoke-console` asks every replica from inside
itself (`kubectl exec`, so the Service can't hide a broken one) for `/ready`,
`/api/status` and the page, and exits non-zero if any fails.

With Docker (mounts `~/.ssh/wigle_sync_ed25519`, override with `PI_SSH_KEY_HOST_PATH`):

```bash
docker compose build
docker compose run --rm wigle-sync --dry-run
docker compose run --rm wigle-sync
```

## Configuration

See `.env.template` for everything. In short: `WIGLE_API_NAME`/`WIGLE_API_TOKEN`
come from wigle.net → Account → API Token, and `PI_*` describes how to reach the
Pi and where its logs live.

## Console (`https://wigle.brick.nozdormu.cloud`)

A read-only status page in the same style as chucks-wisdom's console
(`console.py`, `stats.py`, `templates/console.html`, image built from
`Dockerfile.web`). Four tiles across the top: next sync, the last sync with the Pi
(OK, failed, or waiting for the internet) and what it uploaded (files and MB), the
all-time total (files and MB). Faults from the sync job appear under them only
when there are any, each distinct one once with a count. Then, down the page:
the Almanac, After action, your WiGLE rank plus the latest uploads' processing
state, and **Logs** (collapsed until opened; it remembers), each hourly run of
the last 96h as a row. The older 96h strip of runs is disabled with `RUN_STRIP`
in `templates/console.html`. `/api/status` serves the same data as JSON.

**After action** (collapsed until opened; it remembers): a report on each
recent drive file, newest first, one file at a time (`report.py`). The sync
builds it while it has the `.wiglecsv` and logs it as one "After-action report"
line, so it lasts as long as Loki's 4 days. It shows the drive's length and
distance, devices by type, LED2's on-time rebuilt from the rows of the kinds it alerts for
(the LED's own 60 s rule), sightings and new devices per minute, stretches
with no rows (no GPS fix?), Wi-Fi signal, channels per band, how often devices
were seen again, the most-seen networks, and each detection with its name,
address, time and where it was loudest. Names, places and times are in it by
choice; it goes to Loki, never to git. Kismet's CSV has no Bluetooth RSSI, no
GPS accuracy and no Wi-Fi security beyond WPS, so none of those are shown.

The all-time totals (`wigle_sync_files_uploaded_since_launch`,
`wigle_sync_bytes_uploaded_since_launch`) live in the Pushgateway: each run that
uploads reads them back and pushes them increased. A run never restarts a total
from its own count, since an empty gateway may just have lost its data. Instead,
every run checks the gateway, and a total that's missing is recounted from
WiGLE's upload history (which includes any uploads made outside wigle-sync) and
put back, so a gateway that lost its volume heals on the next run (#20). To
recount by hand:

```bash
poetry run python sync.py --seed-totals --dry-run   # print the counts
PUSHGATEWAY_URL=http://localhost:9091 poetry run python sync.py --seed-totals
```

It reads from Prometheus (Pushgateway + kube-state-metrics), Loki and the WiGLE
API (cached 10 min). Each source is independent, so one being down only blanks
its own panel. Answers come from a stale-while-revalidate cache: past its
15s TTL the last status is served at once while a background thread rebuilds
it, because a cold build takes ~10s (mostly Loki's 96h queries). The console
builds the first status at start-up, so only a request in its first seconds
waits.

Argo CD deploys all of `k8s_config/` from `main` (brick-k8s-config's
`argocd/apps/wigle-sync.yaml`), so a merge is the deploy, within about 3
minutes; a change made by hand is put back. To try a branch on the cluster
first: `scripts/trial-branch wigle-sync <branch>` in brick-k8s-config (and `scripts/trial-branch wigle-sync main` after the merge).

`wigle.brick.nozdormu.cloud` is served through brick9000's proxy, over HTTPS
(see `brick-k8s-config`'s README, "LAN names for ingresses"), so it opens from
any device on the home WiFi, phones included, with no setup.

Locally: port-forward Prometheus (9090) and Loki (3100), then
`docker compose up wigle-console` and open http://localhost:5000.

## Search (`https://wigle.brick.nozdormu.cloud/#search`)

The console's second tab searches everything brick69 and bigragnar have
scanned: by part of a name (any name a device has used) or of an address
(`aabbcc`, `AA-BB-CC` and `aa:bb:cc` are the same), by type, by which Pi heard
it, and by day. Opening a device shows where and when it was heard.

The data is one SQLite file, `scans.db` (`scandb.py`: drives, devices, their
names, sightings), on the volume `wigle-scans-data`. A SQLite file belongs to
one pod and the console runs as two, so **wigle-scans** (`scans_api.py`, from
the console's image) holds it, inside the cluster only. The console
(`/api/scans/*`) passes questions on and has no way to add anything.

- **Filling it:** at the end of each Pi's sync, `scans_client.py` compares the
  Pi's `uploaded/` with the drives the database has and sends the missing ones,
  newest first, for up to 15 minutes a run. So the first runs load the whole
  history, and anything missed while either end was away goes next time. It
  never fails a sync (`wigle_sync_scans_indexed` counts what went).
- **All of it:** unlike uploads, it keeps the friendly networks, the Pis' own
  radios and the sessions that never moved. What it can't have is what the
  `.wiglecsv` leaves out: devices heard without a GPS fix, and Bluetooth signal
  strength from Kismet (shown as "—").
- A file the format check refuses is noted in `drives.problems` and not sent again.
- **To start over**, delete `scans.db*` and restart the pod: the next syncs
  refill it from what the Pis still hold (drives already pruned from a full SD
  card are then gone). A copy of the file:
  `kubectl -n wigle exec deploy/wigle-scans -- python -c "import sqlite3; sqlite3.connect('/data/scans.db').execute('VACUUM INTO ?', ('/data/copy.db',))"`,
  then `kubectl cp` it out and delete `/data/copy.db`.

## Drive replay (`https://radar.brick.nozdormu.cloud`)

The console's other page (`radar.py`, `templates/replay.html`; also at
`/radar` on the console's own name), drawn with [d3](https://d3js.org)
(`static/`, served from here, so the page loads nothing from the internet).
Pick a drive and watch networks appear where and when they were found, with a
scrubbable timeline, a choice of speeds, and Wi-Fi, BLE and Bluetooth filters
that apply to the map, the counts and the timeline. Each drive is framed on
itself.

**The journal** beside the map lists the Wi-Fi names heard up to the cursor,
one row per name with a tally of the networks heard under it (`xfinitywifi
×58`), the most recently heard first; a row flashes when its count goes up,
and scrubbing back rebuilds the tallies. A name no older drive on the page
heard is marked new. A filter box narrows the list, and a toggle hides hidden
networks and default router names (a guess from common ISP and vendor
patterns). It's Wi-Fi only: BLE and Bluetooth names are mostly device models.

**Trips** are listed apart from drives. A road trip goes far from the older
drives' streets, so it plays differently:

- The view follows the car at street level (zooming keeps the car in the
  middle; dragging stops following, the Following button resumes). The car
  rides its own road: the middle of the networks heard every 15 s.
- An inset shows the whole trip, home, the part driven and what the big view
  shows; clicking it jumps there.
- The timeline is the trip unrolled: distance along the road, networks per
  stretch stacked by type, with each stop marked. Towns are the peaks, and
  BLE out on the highway is mostly other cars, so the readout counts the BLE
  heard in the last km.
- Speeds go to 1200x (a trip opens at 600x), and a stop between uploads of
  more than 30 minutes plays as a one-minute pause ("Stopped, 2 d 14 h").

The console's **Almanac** panel (`static/almanac.js`) reads the same data: each
drive's haul of new and repeat networks, discovery so far, sightings by weekday
and hour, distance from the centre, and the mix of types. Clicking a drive
focuses the charts for time, distance and type. It's open unless you shut it,
and `/api/atlas` is only fetched once the panel is showing.

The data comes from WiGLE, not the Pi: each finished upload has a KML of the
networks it located (`/file/kml/<transid>`; it answers 406 to
`Accept: application/json`). An upload never changes once processed, so each
KML is fetched once and kept.

- **Drives**: the newest `RADAR_UPLOADS` (12) local uploads.
- **Trips**: an upload that mostly lies more than `RADAR_TRIP_KM` (50) from
  home is a trip. Those among the newest `RADAR_UPLOADS` + `RADAR_TRIP_UPLOADS`
  (12 + 16) uploads are kept in full as well, so a road trip (brick69 splits
  one into many uploads) doesn't push the local drives out. Each run of them
  is one trip, ending at the next local upload, unless that carries straight
  on from the trip (the last miles home), which then joins it. Older trips are
  dropped, not kept as streets: far from home, they'd draw nothing.
- **New to you**: a network not seen on any earlier drive held here. WiGLE's
  KMLs don't say what was new to WiGLE itself, so this is about your own drives.
- **Older streets**: up to `GHOST_UPLOADS` (60) older local uploads, kept only as
  positions rounded to about 11 m and drawn very faintly under the replay.
  Networks line the roads they were found on, so the old drives trace
  the street grid without a map. They're fetched at most
  `RADAR_FETCHES_PER_REFRESH` (5) per 30-minute refresh, to go easy on WiGLE,
  so after a pod restarts they come back over a few hours.

Wi-Fi names reach the page, for the journal: it's internal (`*.brick`
resolves to a LAN address). Each name is sent once, in the page's `names`
table, and each point carries its index (`s`, -1 for none), which adds about
240 KB gzipped for 22 uploads including a road trip. Names never go in git:
the tests use made-up ones. BLE and Bluetooth names never leave
`radar.parse_kml`. Network IDs are only used, as an in-memory hash, to tell a
first sighting from a repeat; they never reach the page. Positions reach it as metres from the centre, home:
`RADAR_CENTER` (`lat,lon`), an optional key in the `wigle-sync-secrets` Secret,
so home's coordinates never sit in git, or without it an estimate from where
the uploads' middles cluster (local drives gather round home, a trip's uploads
spread out). Setting it makes telling trips from drives sure from the first
refresh after a restart. `/api/atlas` is built once per refresh
and kept gzipped, so a request costs no memory.

The console's readiness probe is `/ready`, which answers 503 until the
radar's first WiGLE load has finished (a minute or so), so a new pod takes no
traffic with an empty radar and a rollout keeps an old pod serving until then.
A failed load counts as finished, so a WiGLE outage doesn't take the console
down. Liveness stays on `/health`.

## Metrics

- **The sync job** pushes `wigle_sync_*` to the Pushgateway at the end of
  each run ("WiGLE Sync" dashboard, `k8s_config/metrics/`).
- **wigle-console** serves `/metrics` (`console_metrics.py`, scraped through
  `k8s_config/metrics/console-podmonitor.yaml`): requests by route, the
  radar's refreshes, drives and contacts, failed status sections, and the
  account's standing on WiGLE (rank, networks and Bluetooth devices found,
  uploads still processing), read from the console's own cached fetch. The
  "WiGLE: console, radar and account" dashboard draws them.
- **wigle-scans** serves `/metrics` too: devices and, per Pi, drives in the
  scans database.
- **The Pi** (`pi/metrics/`, run by `bootstrap.sh`): node-exporter on
  localhost, plus `pi-metrics.py` every 30 s: Kismet's open log size and
  the logs waiting, the GPS fix and satellites, whether the Bluetooth dongle is `hci0`, power and
  throttling flags, home or away. Prometheus can't reach the Pi while it's
  out, so **vmagent** on it (Debian's `victoria-metrics` package,
  `pi/metrics/vmagent.service`) scrapes those and remote-writes to
  `prometheus.brick.nozdormu.cloud`; away, the samples wait in its on-disk
  queue and arrive once it's home (the cluster's Prometheus accepts them up
  to 24 hours late). The queue survives the reboot in between and a pulled
  plug, losing at most the last minute or so it held in memory; the
  Prometheus agent it replaced resent nothing from before a restart (#47).
  `vmagent_remotewrite_pending_data_bytes` is the backlog. The Pi has no RTC, so **chrony** takes GPS
  time from gpsd (run with `-n`) when there's no internet, and those
  samples carry the right time. **fake-hwclock** saves the time at shutdown
  and hourly, so a boot starts near it, and **`wait-for-clock.service`**
  holds Kismet back until chrony has the real time (about 10 s at home,
  about a minute on the GPS with open sky), up to 3 minutes; then Kismet
  starts anyway. How long it waited is `pi_clock_wait_seconds` (and
  `pi_clock_synced_at_boot`). The "brick69" dashboard draws it all.

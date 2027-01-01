#!/usr/bin/env bash
# The dashboard on the 5" HDMI touchscreen (README, "The dashboard on
# brick69's touchscreen"). Run by bootstrap.sh when /etc/default/kismet-pi has
# HDMI_DISPLAY=1, or alone; idempotent.
#
# - The touch panel: SPI on, and the kernel's ads7846 overlay for its XPT2046.
#   The wiring and the calibration are the vendor's for the MPI5008
#   (goodtft/LCD-show, LCD5-show and 99-calibration.conf-5-0). Next boot.
#   The LEDs (pi/leds) use none of its pins: GPIO7-11 and 25.
# - drive-display.service, drawing with Debian's pygame, in Terminus.
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive
LIB=/usr/local/lib/wigle-display

# SDL loads EGL and GLES by name, so no package asks for them: without them
# its KMS/DRM driver stops at "EGL not initialized".
apt-get install -y -q --no-install-recommends python3 python3-pygame python3-structlog fonts-terminus \
    libegl1 libgles2 libegl-mesa0 libgl1-mesa-dri

config=/boot/firmware/config.txt
marker="# wigle-sync: the HDMI touchscreen's touch panel (pi/display/setup-display.sh)"
# The firmware cuts a config.txt line at 98 characters without a word, so the
# calibration has lines of its own: a dtparam after a dtoverlay is that
# overlay's. The empty dtoverlay= ends it, for whatever is added below.
touch_lines=(
    "dtparam=spi=on"
    "dtoverlay=ads7846,cs=1,penirq=25,penirq_pull=2,speed=50000,pmax=255,xohms=150"
    "dtparam=xmin=140,xmax=3951"
    "dtparam=ymin=261,ymax=3998"
    "dtoverlay="
)
block=$(printf '%s\n' "$marker" "${touch_lines[@]}")
if [[ -f $config && $(<"$config") != *"$block"* ]]; then
    printf '\n%s\n' "$block" >> "$config"
    echo "added the touch panel to $config"
    echo "note: reboot for the touch panel"
fi

# Kismet's web login, which drive-display.py asks Kismet with.
bash "$SRC/../setup-kismet-login.sh"

install -d -m 755 "$LIB"
install -m 644 "$SRC/drive-display.py" "$SRC/drive_art.py" "$SRC/drive_data.py" "$SRC/detect.py" \
    "$SRC/../handheld_common.py" "$LIB/"
install -m 644 "$SRC/drive-display.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable drive-display.service
systemctl restart drive-display.service
echo "display: drive-display running"

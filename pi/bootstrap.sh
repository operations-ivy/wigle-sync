#!/usr/bin/env bash
# Builds a wardriving Pi from a fresh Raspberry Pi OS (or Kali) install: Kismet
# on wlan_mon0 (and a 2.4 GHz wlan_mon1 with WIFI_SPLIT=1) and Bluetooth on hci0 (a USB dongle with the onboard Bluetooth
# turned off; on a zero2w the onboard Bluetooth itself) with gpsd, the home-wifi stop, the log size watch and the wigle-sync
# user. Idempotent; re-run after changing pi/.
#
# On a Raspberry Pi Zero 2 W (zero2w/pi-profile, or PI_PROFILE in the
# settings) it also fits all that into 512 MB (zero2w/setup-zero2w.sh) and
# skips the RGB status LEDs; EINK=1 and PISUGAR=1 add the handheld's e-ink
# display and PiSugar battery. On brick69's Pi 3B+ only PISUGAR=1 applies
# (its PiSugar 2 Plus, model "PiSugar 2 Pro" in /etc/wigle-pi/handheld.yaml).
#
#   scp -r pi zaphod@<pi>:/tmp/wigle-pi
#   ssh zaphod@<pi> 'sudo install -m 600 /tmp/wigle-pi/kismet-pi.env.example /etc/default/kismet-pi'
#   ssh -t zaphod@<pi> 'sudoedit /etc/default/kismet-pi'
#   ssh zaphod@<pi> 'sudo bash /tmp/wigle-pi/bootstrap.sh'
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
SETTINGS=/etc/default/kismet-pi
KISMET_USER=zaphod
LOG_DIR=/var/log/kismet

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
[[ -f $SETTINGS ]] || { echo "$SETTINGS missing; start from $SRC/kismet-pi.env.example" >&2; exit 1; }
# shellcheck source=kismet-pi.env.example
. "$SETTINGS"
[[ -n ${HOME_WIFI_SSID:-} ]] || { echo "HOME_WIFI_SSID is empty in $SETTINGS" >&2; exit 1; }
chmod 600 "$SETTINGS"
PROFILE=$(PI_PROFILE=${PI_PROFILE:-auto} sh "$SRC/zero2w/pi-profile")
echo "board profile: $PROFILE"

# --- packages -----------------------------------------------------------------
. /etc/os-release
export DEBIAN_FRONTEND=noninteractive
if [[ $ID != kali ]]; then
    # Debian's kismet lags years behind; Kismet's own repo tracks releases.
    keyring=/usr/share/keyrings/kismet-archive-keyring.gpg
    if [[ ! -s $keyring ]]; then
        curl -fsSL https://www.kismetwireless.net/repos/kismet-release.gpg.key | gpg --dearmor -o "$keyring"
    fi
    echo "deb [signed-by=$keyring] https://www.kismetwireless.net/repos/apt/release/$VERSION_CODENAME $VERSION_CODENAME main" \
        > /etc/apt/sources.list.d/kismet.list
fi
# Kismet runs as $KISMET_USER, so its capture helpers must be privileged for the
# kismet group. Kali's packages ask kismet-capture-common/..., Kismet's repo kismet-common/...
debconf-set-selections <<'SEL'
kismet-capture-common kismet-capture-common/install-setuid boolean true
kismet-capture-common kismet-common/install-setuid boolean true
SEL
apt-get update -q
apt-get install -y -q kismet gpsd gpsd-clients iw acl
usermod -aG kismet "$KISMET_USER"
# gpsd adopts a USB GPS on its udev "add" event, so one plugged in before gpsd
# was installed is ignored until replugged. Replay the event.
udevadm trigger --action=add --subsystem-match=tty

# --- files --------------------------------------------------------------------
changed_links=0
changed_journald=0
while read -r rel; do
    dest="/${rel#./}"
    mode=644
    [[ -x "$SRC/rootfs/$rel" ]] && mode=755
    cmp -s "$SRC/rootfs/$rel" "$dest" && continue
    install -D -m "$mode" -o root -g root "$SRC/rootfs/$rel" "$dest"
    echo "installed $dest"
    # A changed .link only renames radios once they're re-plugged or the Pi reboots.
    [[ $dest == /etc/systemd/network/*.link ]] && changed_links=1
    [[ $dest == /etc/systemd/journald.conf.d/* ]] && changed_journald=1
done < <(cd "$SRC/rootfs" && find . -type f | sort)
# Kismet's Wi-Fi sources (kismet_site.conf includes them): wlan_mon0 alone, or
# split by band with a 2.4 GHz dongle as wlan_mon1 (WIFI_SPLIT=1). Kismet reads
# them when it starts.
wifi_sources=wifi-one.conf
[[ ${WIFI_SPLIT:-0} == 1 ]] && wifi_sources=wifi-split.conf
if ! cmp -s "$SRC/kismet/$wifi_sources" /etc/kismet/kismet_wifi.conf; then
    install -m 644 "$SRC/kismet/$wifi_sources" /etc/kismet/kismet_wifi.conf
    echo "installed /etc/kismet/kismet_wifi.conf ($wifi_sources); restart Kismet or reboot to use it"
fi
# This Pi's own wlan_mon1 (WIFI_MON1_USB): a .link that sorts before the shared
# ones, since the first matching .link wins. brick69's T2U Nano would otherwise
# match 10-wlan_mon0-rtl8811au.link beside its RTL8821CU.
local_link=/etc/systemd/network/05-wlan_mon1-local.link
if [[ -n ${WIFI_MON1_USB:-} ]]; then
    [[ $WIFI_MON1_USB =~ ^[0-9a-f]{4}:[0-9a-f]{4}$ ]] || { echo "WIFI_MON1_USB is vendor:product, like 2357:011e" >&2; exit 1; }
    want=$(printf '%s\n' "# This Pi's 2.4 GHz capture radio (WIFI_MON1_USB in $SETTINGS, pi/bootstrap.sh)." \
        "[Match]" "Property=ID_VENDOR_ID=${WIFI_MON1_USB%%:*} ID_MODEL_ID=${WIFI_MON1_USB##*:}" "" "[Link]" "Name=wlan_mon1")
    if [[ ! -f $local_link || $(<"$local_link") != "$want" ]]; then
        printf '%s\n' "$want" > "$local_link"
        echo "installed $local_link ($WIFI_MON1_USB is wlan_mon1)"
        changed_links=1
    fi
elif [[ -f $local_link ]]; then
    rm -f "$local_link"
    echo "removed $local_link"
    changed_links=1
fi
# journald reads its drop-ins only when it starts; flush moves what's in RAM to disk.
if (( changed_journald )); then
    systemctl restart systemd-journald.service
    journalctl --flush
fi

# --- the phone AP, retired 2026-10-15 ------------------------------------------
# Its RTL8188EUS dongle's USB slot went to a long-range Bluetooth dongle. Remove
# what earlier runs installed: the hostapd/dnsmasq units and config (the AP
# passphrase), the radio's name, and the patched DKMS driver and its blacklist.
for unit in kismet-ap.service kismet-ap-dnsmasq.service; do
    if [[ -e /etc/systemd/system/$unit ]]; then
        systemctl disable --now "$unit" 2>/dev/null || true
        rm -f "/etc/systemd/system/$unit"
        echo "removed $unit"
    fi
done
rm -rf /etc/kismet-ap /etc/hostapd/hostapd-wlan_ap.conf /etc/systemd/network/10-wlan_ap.link
if dpkg -s hostapd >/dev/null 2>&1; then apt-get purge -y -q hostapd; fi
# `dkms remove` wants module/version; read each version from `dkms status`.
if command -v dkms >/dev/null; then
    dkms status -m realtek-rtl8188eus 2>/dev/null | sed -n 's|^\(realtek-rtl8188eus/[^,:]*\).*|\1|p' | sort -u |
        while read -r mv; do
            dkms remove "$mv" --all && echo "removed $mv" || echo "dkms couldn't remove $mv; removing its files below"
        done
fi
# DKMS can't remove a module whose source is gone, so drop the built module too.
rm -rf /usr/src/realtek-rtl8188eus-* /var/lib/dkms/realtek-rtl8188eus /etc/modprobe.d/rtl8188eus.conf
if compgen -G "/lib/modules/*/updates/dkms/8188eu.ko*" >/dev/null; then
    rm -f /lib/modules/*/updates/dkms/8188eu.ko*
    depmod -a
    echo "removed the 8188eu module"
fi

install -d -m 2770 -o "$KISMET_USER" -g kismet "$LOG_DIR"

# Bluetooth is hci0: the onboard chip (BT_ONBOARD=1; by default on the zero2w
# handheld, the user, 2026-11-17, and on brick69 since 2026-11-21) or a USB
# dongle, with the onboard one turned off so the dongle is always hci0. The
# onboard chip shares its antenna with wlan_host. Takes effect at the next boot.
bt_onboard=${BT_ONBOARD:-}
[[ -n $bt_onboard ]] || { [[ $PROFILE == zero2w ]] && bt_onboard=1 || bt_onboard=0; }
bt_reboot=0
config=/boot/firmware/config.txt
if (( bt_onboard )); then
    if [[ -f $config ]] && grep -qx "dtoverlay=disable-bt" "$config"; then
        sed -i -e '/^# wigle-sync: onboard Bluetooth off; a USB dongle is hci0 (pi\/bootstrap.sh)$/d' \
            -e '/^dtoverlay=disable-bt$/d' "$config"
        echo "onboard Bluetooth turned back on in $config"
        bt_reboot=1
    fi
elif [[ -f $config ]] && ! grep -qx "dtoverlay=disable-bt" "$config"; then
    printf '\n# wigle-sync: onboard Bluetooth off; a USB dongle is hci0 (pi/bootstrap.sh)\ndtoverlay=disable-bt\n' >> "$config"
    echo "onboard Bluetooth turned off in $config"
    bt_reboot=1
fi

# A Bluetooth adapter can come up soft-blocked; Kismet's hci0 source needs it
# unblocked. systemd-rfkill saves the state, so this survives reboots.
for r in /sys/class/rfkill/rfkill*; do
    [[ -e $r/type && $(<"$r/type") == bluetooth && $(<"$r/soft") == 1 ]] || continue
    echo 0 > "$r/soft"
    echo "unblocked $(<"$r/name")"
done

# --- services -----------------------------------------------------------------
udevadm control --reload
systemctl daemon-reload
nmcli general reload conf 2>/dev/null || systemctl reload NetworkManager
systemctl enable gpsd.socket wifi-regdomain.service wifi-profile-guard.service kismet.service kismet-prune-uploaded.timer
systemctl start wifi-regdomain.service
# Kismet itself is left alone: starting it at home would record a home session.

bash "$SRC/setup-kismet-size-watch.sh"
# The login first: pi-metrics (started by setup-metrics.sh), eink-status and
# status-leds load it with LoadCredential, and a unit whose credential file is
# missing fails to start, which stopped a first run on a fresh card (#65).
bash "$SRC/setup-kismet-login.sh"
# The phone AP (KISMET_AP_SSID), or its removal: after the login, which its unit loads.
bash "$SRC/ap/setup-ap.sh"
bash "$SRC/metrics/setup-metrics.sh"
if [[ $PROFILE == zero2w ]]; then
    bash "$SRC/zero2w/setup-zero2w.sh"
else
    bash "$SRC/leds/setup-leds.sh"
fi
[[ ${PISUGAR:-0} == 1 ]] && bash "$SRC/pisugar/setup-pisugar.sh"
[[ ${EINK:-0} == 1 ]] && bash "$SRC/eink/setup-eink.sh"
[[ ${HDMI_DISPLAY:-0} == 1 ]] && bash "$SRC/display/setup-display.sh"
if [[ -n ${WIGLE_SYNC_PUBKEY:-} ]]; then
    bash "$SRC/setup-pi-user.sh" "$WIGLE_SYNC_PUBKEY"
else
    echo "WIGLE_SYNC_PUBKEY empty; skipped the wigle-sync user"
fi

# --- checks -------------------------------------------------------------------
status=0
check() { if "${@:2}" >/dev/null 2>&1; then echo "ok:   $1"; else echo "FAIL: $1"; status=1; fi; }
check "wlan_mon0 exists" ip link show wlan_mon0
check "wlan_host exists" ip link show wlan_host
phy_supports() { local phy; phy=$(iw dev "$1" info | awk '/wiphy/ {print "phy"$2}'); iw phy "$phy" info | sed -n '/Supported interface modes/,/^\t[^\t]/p' | grep -qx "[[:space:]]*\* $2"; }
check "wlan_mon0 supports monitor mode" phy_supports wlan_mon0 monitor
check "kismet_site.conf includes the Wi-Fi sources" grep -qx "include=/etc/kismet/kismet_wifi.conf" /etc/kismet/kismet_site.conf
check "Kismet captures from wlan_mon0" grep -q "^source=wlan_mon0" /etc/kismet/kismet_wifi.conf
if [[ ${WIFI_SPLIT:-0} == 1 ]]; then
    check "wlan_mon1 exists (the 2.4 GHz radio)" ip link show wlan_mon1
    check "wlan_mon1 supports monitor mode" phy_supports wlan_mon1 monitor
    check "Kismet captures from wlan_mon1" grep -q "^source=wlan_mon1" /etc/kismet/kismet_wifi.conf
fi
if [[ -n ${KISMET_AP_SSID:-${AP_SSID:-}} ]]; then  # AP_SSID: the old AP's name (pi/ap/setup-ap.sh)
    check "the phone AP profile exists (kismet-ap)" nmcli -t connection show kismet-ap
    check "kismet-ap-switch running" systemctl is-active kismet-ap-switch.service
    check "wlan_host can be an AP" phy_supports wlan_host AP
fi
check "kismet_site.conf captures from hci0" grep -q "^source=hci0" /etc/kismet/kismet_site.conf
check "hci0 exists" test -e /sys/class/bluetooth/hci0
if (( bt_onboard )); then
    check "hci0 is the onboard Bluetooth" sh -c 'grep -qx "DRIVER=hci_uart_bcm" /sys/class/bluetooth/hci0/device/uevent'
else
    # The dongle, not the onboard chip (hci_uart_bcm): needs disable-bt and a reboot.
    check "hci0 is a USB adapter" sh -c 'grep -qx "DRIVER=btusb" /sys/class/bluetooth/hci0/device/uevent'
fi
bt_unblocked() { local r; for r in /sys/class/rfkill/rfkill*; do [[ $(<"$r/type") == bluetooth && $(<"$r/soft") == 1 ]] && return 1; done; return 0; }
check "bluetooth not blocked" bt_unblocked
# Kismet's packages grant file capabilities when setcap exists, else setuid root.
helper_privileged() { test -u "$1" || /usr/sbin/getcap "$1" | grep -q cap_net_raw; }
check "kismet capture helper is privileged" helper_privileged /usr/bin/kismet_cap_linux_wifi
check "kismet bluetooth helper is privileged" helper_privileged /usr/bin/kismet_cap_linux_bluetooth
check "node-exporter answers on localhost" sh -c 'curl -fsS http://127.0.0.1:9100/metrics | grep -q "^pi_gps_fix_mode"'
check "vmagent running" systemctl is-active vmagent.service
check "chrony running" systemctl is-active chrony.service
check "fake-hwclock has a saved time" test -s /etc/fake-hwclock.data
check "Kismet waits for the clock" sh -c 'systemctl show -p Wants kismet.service | grep -q wait-for-clock.service'
check "journal kept across reboots" test -d /var/log/journal
if [[ $PROFILE == zero2w ]]; then
    check "swap is zram only" sh -c 'swapon --noheadings --show=NAME | grep -q zram && ! swapon --noheadings --show=TYPE | grep -qx file'
    check "Kismet's memory caps installed" test -s /etc/kismet/kismet_lowmem.conf
    # The one OTG port must be a USB host for the hub (not a pwnagotchi's gadget).
    check "USB port is a host (the hub)" sh -c 'ls /sys/bus/usb/devices/ | grep -q "^usb"'
fi
if [[ ${PISUGAR:-0} == 1 ]]; then
    check "pisugar-watch running" systemctl is-active pisugar-watch.service
    # Its metrics say whether a battery reading came back (the first poll is at start):
    # pisugar-server can answer while the board's I2C pins don't touch.
    check "the PiSugar gives battery readings" sh -c 'for _ in 1 2 3 4 5 6 7 8 9 10; do grep -qx "pi_pisugar_up 1" /run/node-exporter-textfile/pisugar.prom 2>/dev/null && exit 0; sleep 1; done; exit 1'
fi
[[ ${EINK:-0} == 1 ]] && check "eink-status running" systemctl is-active eink-status.service
[[ ${HDMI_DISPLAY:-0} == 1 ]] && check "drive-display running" systemctl is-active drive-display.service
check "gpsd sees a device" sh -c 'timeout 10 gpspipe -w -n 5 2>/dev/null | grep -q "\"class\":\"DEVICES\".*\"path\""'
(( changed_links )) && echo "note: interface names changed; reboot to apply them"
(( bt_reboot )) && echo "note: reboot for the Bluetooth change (hci0) to take effect"
[[ $PROFILE == zero2w ]] && echo "note: the zero2w profile's swap, GPU, SPI and I2C changes take effect at the next boot"
exit $status

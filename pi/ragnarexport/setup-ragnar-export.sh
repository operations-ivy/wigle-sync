#!/usr/bin/env bash
# Install the wardrive exporter on a Ragnar box (bigragnar) and the SFTP-only
# wigle-sync user that collects its files. Run with sudo from a copy of pi/:
#   scp -r pi/ragnarexport pi/setup-pi-user.sh ragnar@bigragnar.local:/tmp/
#   ssh -t ragnar@bigragnar.local \
#     "sudo bash /tmp/ragnarexport/setup-ragnar-export.sh '$(cat ~/.ssh/wigle_sync_ed25519.pub)'"
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
PUBKEY="${1:?usage: setup-ragnar-export.sh '<wigle-sync ssh public key>'}"
OUT_DIR=/var/log/wardrive
install -d -m 755 "$OUT_DIR"
install -d /usr/local/lib/ragnar-export
install -m 644 "$here/ragnar_export.py" /usr/local/lib/ragnar-export/ragnar_export.py
install -m 644 "$here/ragnar-export.service" /etc/systemd/system/ragnar-export.service
install -m 644 "$here/ragnar-export.timer" /etc/systemd/system/ragnar-export.timer
[ -f /etc/default/ragnar-export ] || printf '# RAGNAR_URL=http://127.0.0.1:8000\n# RAGNAR_EXPORT_DIR=%s\n' "$OUT_DIR" > /etc/default/ragnar-export
command -v setfacl >/dev/null || apt-get install -y acl
LOG_DIR="$OUT_DIR" bash "$here/../setup-pi-user.sh" "$PUBKEY"
# Ragnar's own upload services, unreachable from this box whatever its settings
# say: wigle-sync uploads from the cluster, with the friendly networks left out.
# ragnar_export.py also turns the settings off each run.
if ! grep -q '# ragnar-export: no uploads' /etc/hosts; then
    hosts='api.wigle.net wigle.net wdgwars.pl wardrift.net api.pushover.net'
    printf '0.0.0.0 %s  # ragnar-export: no uploads\n:: %s  # ragnar-export: no uploads\n' "$hosts" "$hosts" >> /etc/hosts
fi
systemctl daemon-reload
systemctl enable --now ragnar-export.timer
systemctl start ragnar-export.service
ls -l "$OUT_DIR"

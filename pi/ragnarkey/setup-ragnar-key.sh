#!/usr/bin/env bash
# Install the Ragnar key daemon on a Ragnar box (bigragnar). Run with sudo from
# a copy of pi/ragnarkey:
#   scp -r pi/ragnarkey ragnar@bigragnar.local:/tmp/ragnarkey
#   ssh -t ragnar@bigragnar.local 'sudo bash /tmp/ragnarkey/setup-ragnar-key.sh'
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
python3 -c 'import serial' || apt-get install -y python3-serial
install -d /usr/local/lib/ragnar-key
install -m 644 "$here/ragnar_key.py" /usr/local/lib/ragnar-key/ragnar_key.py
install -m 644 "$here/ragnar-key.service" /etc/systemd/system/ragnar-key.service
[ -f /etc/default/ragnar-key ] || printf '# RAGNAR_URL=http://127.0.0.1:8000\n# RAGNAR_KEY_PORT=/dev/serial/by-id/...\n' > /etc/default/ragnar-key
usermod -aG dialout ragnar
systemctl daemon-reload
systemctl enable --now ragnar-key.service
systemctl --no-pager status ragnar-key.service | head -5

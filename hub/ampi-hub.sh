#!/usr/bin/env bash
# The hub (docs/DEVICE.md): on the home computer, keeps Ampi's phone forwarded over USB (adb) and offers it to the
# server over SSH, so ampi-tools there reaches it at /run/ampi-device/device.sock. Opens no port at home.
#
#   AMPI_SERVER=ampidevice@your.server  hub/ampi-hub.sh            (hub/ampi-hub.service runs it under systemd)
#
# Optional: AMPI_HUB_KEY (default ~/.ssh/ampi-hub), AMPI_PHONE_SERIAL (adb -s, when more than one device is
# plugged in), AMPI_HUB_PORT (the local port adb forwards, default 7310; only this computer can reach it).
set -u
SERVER=${AMPI_SERVER:?set AMPI_SERVER=ampidevice@your.server}
KEY=${AMPI_HUB_KEY:-$HOME/.ssh/ampi-hub}
PORT=${AMPI_HUB_PORT:-7310}
SERIAL=${AMPI_PHONE_SERIAL:-}

adb_() { if [[ -n $SERIAL ]]; then adb -s "$SERIAL" "$@"; else adb "$@"; fi; }

# adb drops its forward when the phone is unplugged or restarts: put it back every 15 s (it's idempotent).
keep_forward() {
  while true; do
    adb_ forward "tcp:$PORT" localabstract:ampi-device >/dev/null 2>&1
    sleep 15
  done
}
keep_forward &
FWD=$!
trap 'kill $FWD 2>/dev/null' EXIT

while true; do
  # The server's host key must already be in known_hosts (docs/DEVICE.md): never accept a new one here.
  ssh -N -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
    -R "/run/ampi-device/device.sock:127.0.0.1:$PORT" "$SERVER"
  echo "ampi-hub: the link to $SERVER ended ($?); again in 20 s" >&2
  sleep 20
done

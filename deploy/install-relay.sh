#!/usr/bin/env bash
# The Ampi relay on this server, until it has a server of its own (docs/RELAY.md, "On the current server"). Run as root
# from a checkout, after install-dash.sh (its Certbot and its port-80 path for Let's Encrypt are used here):
#   sudo bash deploy/install-relay.sh relay HOST [PORT]   the relay: PORT 8443 by default (443 is the dashboard's), with
#                                                          the dashboard's IP-address certificate (a second one for the
#                                                          same address would run into Let's Encrypt's weekly limit)
#   sudo bash deploy/install-relay.sh box [NAME]          this server as a box too: its link to the relay above, and the
#                                                          gateway's relay socket (needs install-phone.sh of this checkout)
#   sudo bash deploy/install-relay.sh --uninstall         both
set -euo pipefail

SRC=$(cd "$(dirname "$0")/.." && pwd)
LIB=/usr/local/lib/ampi-relay
ETC=/etc/ampi-relay
HOOK=/etc/letsencrypt-ampi/renewal-hooks/deploy/ampi-relay
PHONE_CONF=/etc/ampi-phone/config.json
[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }

# Writes "relay" and "box" into the gateway's config.json (or, with "" "", removes them); nothing else there changes.
phone_config() {
  [[ -f $PHONE_CONF ]] || return 0
  python3 - "$PHONE_CONF" "$1" "$2" <<'PY'
import json, os, sys, tempfile
path, relay, box = sys.argv[1:]
st = os.stat(path)
c = json.load(open(path, encoding="utf-8"))
c.pop("relay", None), c.pop("box", None)
if relay:
    c.update(relay=relay, box=box)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
with os.fdopen(fd, "w", encoding="utf-8") as f:
    json.dump(c, f, indent=2)
    f.write("\n")
    os.fchown(f.fileno(), st.st_uid, st.st_gid)
    os.fchmod(f.fileno(), st.st_mode & 0o777)
os.replace(tmp, path)
PY
}

code() {
  install -d -o root -g root -m 755 "$LIB" "$LIB/ampi_relay"
  for f in __init__.py relay.py box.py; do
    install -o root -g root -m 644 "$SRC/src/ampi_relay/$f" "$LIB/ampi_relay/$f"
  done
  install -o root -g root -m 644 "$SRC/deploy/ampi-relay-run.py" "$LIB/run.py"
  install -d -o root -g root -m 755 "$ETC"
}

if [[ ${1:-} == --uninstall ]]; then
  systemctl disable --now ampi-relay-box.service ampi-phone-relay.socket ampi-relay.service 2>/dev/null || true
  rm -f /etc/systemd/system/ampi-relay.service /etc/systemd/system/ampi-relay-box.service \
    /etc/systemd/system/ampi-phone-relay.socket /etc/systemd/system/ampi-phone.service.d/relay.conf "$HOOK"
  systemctl daemon-reload
  phone_config "" ""
  systemctl try-restart ampi-phone.service
  if [[ -f $ETC/ufw ]]; then ufw --force delete allow "$(cat "$ETC/ufw")/tcp" >/dev/null 2>&1 || true; fi
  rm -rf "$LIB" "$ETC"
  userdel ampirelay 2>/dev/null || true
  echo "Removed."
  exit 0
fi

case ${1:-} in
relay)
  HOST=${2:-}
  PORT=${3:-8443}
  [[ $HOST =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "Give this server's public IPv4 address" >&2; exit 1; }
  ip -4 -o addr show | grep -qF " $HOST/" || { echo "$HOST isn't an address of this server" >&2; exit 1; }
  [[ $PORT =~ ^[0-9]{2,5}$ && $PORT -ne 443 && $PORT -ne 80 && $PORT -lt 65536 ]] || { echo "PORT: a free port (not 80 or 443)" >&2; exit 1; }
  ! ss -ltnH "sport = :$PORT" | grep -q . || systemctl is-active -q ampi-relay || { echo "Port $PORT is taken" >&2; exit 1; }
  [[ -f /etc/letsencrypt-ampi/live/ampi/fullchain.pem ]] || { echo "Run install-dash.sh first (its certificate)" >&2; exit 1; }

  echo "==> Code"
  code
  [[ -f $ETC/boxes ]] || install -o root -g root -m 644 /dev/null "$ETC/boxes"
  getent group ampirelay-cert >/dev/null || groupadd --system ampirelay-cert
  install -d -o root -g ampirelay-cert -m 750 "$ETC/tls"

  echo "==> The certificate: the dashboard's, for $HOST"
  cert=/etc/letsencrypt-ampi/live/ampi/fullchain.pem
  openssl x509 -in "$cert" -noout -checkip "$HOST" | grep -q 'does match' || { echo "$cert isn't for $HOST (install-dash.sh)" >&2; exit 1; }
  # certbot keeps its files for root; after every renewal this copies them to $ETC/tls for the relay's group.
  install -d -o root -g root -m 755 "$(dirname "$HOOK")"
  cat > "$HOOK" <<'SH'
#!/bin/sh
case "$RENEWED_LINEAGE" in */live/ampi) ;; *) exit 0 ;; esac
install -o root -g ampirelay-cert -m 640 "$RENEWED_LINEAGE/fullchain.pem" /etc/ampi-relay/tls/fullchain.pem.new
install -o root -g ampirelay-cert -m 640 "$RENEWED_LINEAGE/privkey.pem" /etc/ampi-relay/tls/privkey.pem.new
mv -f /etc/ampi-relay/tls/privkey.pem.new /etc/ampi-relay/tls/privkey.pem
mv -f /etc/ampi-relay/tls/fullchain.pem.new /etc/ampi-relay/tls/fullchain.pem
SH
  chmod 755 "$HOOK"
  RENEWED_LINEAGE=/etc/letsencrypt-ampi/live/ampi "$HOOK"
  openssl x509 -in "$ETC/tls/fullchain.pem" -noout -enddate -ext subjectAltName

  echo "==> The service, port $PORT"
  sed -e "s#--port 443 --cert /etc/letsencrypt/live/RELAY.NAME/fullchain.pem --key /etc/letsencrypt/live/RELAY.NAME/privkey.pem#--port $PORT --cert $ETC/tls/fullchain.pem --key $ETC/tls/privkey.pem#" \
    "$SRC/deploy/ampi-relay.service" > /etc/systemd/system/ampi-relay.service
  grep -q -- "--port $PORT " /etc/systemd/system/ampi-relay.service || { echo "ampi-relay.service didn't take the port" >&2; exit 1; }
  printf '%s:%s\n' "$HOST" "$PORT" > "$ETC/address"
  systemctl daemon-reload
  systemctl enable ampi-relay.service >/dev/null 2>&1
  systemctl restart ampi-relay.service
  if command -v ufw >/dev/null && ! ufw status | grep -q "^$PORT/tcp"; then
    ufw allow "$PORT/tcp" comment ampi-relay >/dev/null
    echo "$PORT" > "$ETC/ufw"  # ours to remove
  fi
  sleep 2

  echo "==> Check: an unknown box looks offline"
  python3 - "$HOST" "$PORT" <<'PY'
import json, socket, ssl, sys
host, port = sys.argv[1], int(sys.argv[2])
with socket.create_connection((host, port), 10) as raw, ssl.create_default_context().wrap_socket(raw, server_hostname=host) as s:
    s.sendall(b'{"v": 1, "phone": "aaaaaaaaaaaaaaaaaaaa"}\n')
    print("    relay answers:", s.makefile().readline().strip())
PY
  echo "Done. The relay is at $HOST:$PORT. Make this server a box too: install-relay.sh box"
  ;;

box)
  NAME=${2:-$(hostname -s)}
  [[ -f $ETC/address ]] || { echo "Install the relay first (install-relay.sh relay HOST)" >&2; exit 1; }
  RELAY=$(cat "$ETC/address")
  grep -q RELAY_SOCKET /usr/local/lib/ampi-phone/ampi_phone/gateway.py 2>/dev/null \
    || { echo "The gateway here is older than this checkout: run install-phone.sh first" >&2; exit 1; }
  [[ -f $PHONE_CONF ]] || { echo "$PHONE_CONF is missing (install-phone.sh)" >&2; exit 1; }

  echo "==> Code and the box's key"
  code
  getent group ampirelay >/dev/null || groupadd --system ampirelay
  id ampirelay >/dev/null 2>&1 || useradd --system --gid ampirelay --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin ampirelay
  if [[ -f $ETC/box.toml && ! -s $ETC/box.key ]]; then
    echo "$ETC/box.toml is there but its key isn't: remove the box (ampi-relay remove ID) and box.toml, then run this again" >&2
    exit 1
  fi
  if [[ -f $ETC/box.toml ]] && ! grep -qxF "relay = \"$RELAY\"" "$ETC/box.toml"; then
    sed -i "s#^relay = .*#relay = \"$RELAY\"#" "$ETC/box.toml"  # the relay moved: phones pair again
  fi
  if [[ ! -f $ETC/box.toml ]]; then
    out=$(python3 -I "$LIB/run.py" --boxes "$ETC/boxes" add "$NAME")
    box=$(printf '%s\n' "$out" | sed -n 's/^box id: *//p')
    key=$(printf '%s\n' "$out" | sed -n 's/^box key: *//p')
    [[ $box =~ ^[a-z2-7]{20}$ && -n $key ]] || { echo "ampi-relay add said: $out" >&2; exit 1; }
    install -o root -g ampirelay -m 640 /dev/null "$ETC/box.key"
    printf '%s\n' "$key" > "$ETC/box.key"
    cat > "$ETC/box.toml" <<EOF
# This server as a box of the relay on itself (install-relay.sh box). docs/RELAY.md
relay = "$RELAY"
box = "$box"
key_file = "$ETC/box.key"
gateway = "/run/ampi-phone-relay.sock"
pair = "/run/ampi-phone-pair/pair.sock"
EOF
    chmod 644 "$ETC/box.toml"
  fi
  box=$(sed -n 's/^box = "\(.*\)"$/\1/p' "$ETC/box.toml")

  echo "==> The gateway's relay socket and the box's link"
  install -m 644 "$SRC/deploy/ampi-phone-relay.socket" /etc/systemd/system/ampi-phone-relay.socket
  install -m 644 "$SRC/deploy/ampi-relay-box.service" /etc/systemd/system/ampi-relay-box.service
  install -d -m 755 /etc/systemd/system/ampi-phone.service.d
  printf '[Service]\nSockets=ampi-phone-relay.socket\n' > /etc/systemd/system/ampi-phone.service.d/relay.conf
  phone_config "$RELAY" "$box"
  systemctl daemon-reload
  systemctl enable --now ampi-phone-relay.socket >/dev/null 2>&1
  systemctl try-restart ampi-phone.service
  systemctl enable ampi-relay-box.service >/dev/null 2>&1
  systemctl restart ampi-relay-box.service
  sleep 3
  journalctl -u ampi-relay-box -n 3 --no-pager -o cat
  echo "Done. Pair a phone by QR code: ampi-phone pair NAME (phones paired before keep using the direct port)."
  ;;

*)
  sed -n '2,10p' "$0" >&2
  exit 1
  ;;
esac

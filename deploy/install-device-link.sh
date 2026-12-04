#!/usr/bin/env bash
# The link to Ampi's phone (docs/DEVICE.md): the home computer (the hub) logs in over SSH as `ampidevice` and offers
# the phone at /run/ampi-device/device.sock (a reverse forward of a Unix socket). Only ampi-tools can reach that socket;
# the hub can do nothing else on this server: no shell, no TCP forwarding, no forwarding to this server's sockets.
#
#   sudo bash deploy/install-device-link.sh 'ssh-ed25519 AAAA... ampi-hub'   install, with the hub's public key
#   sudo bash deploy/install-device-link.sh --uninstall
#
# It changes sshd only through its own drop-in, checks it with `sshd -t` first and removes it again if sshd objects,
# and reloads (open sessions, yours included, stay).
set -euo pipefail

LINK_USER=ampidevice
USE_GROUP=ampidevice-use
TOOLS_USER=ampitools
CONF_DIR=/etc/ampi-device
# 00-: sshd takes the first value it finds, so this must come before other drop-ins (cloud images ship 50-...).
DROPIN=/etc/ssh/sshd_config.d/00-ampi-device.conf
TMPFILES=/etc/tmpfiles.d/ampi-device.conf

if [[ $EUID -ne 0 ]]; then
  echo "Run as root: sudo bash deploy/install-device-link.sh 'ssh-ed25519 ...'" >&2
  exit 1
fi

reload_sshd() {
  systemctl reload ssh 2>/dev/null || systemctl reload sshd
}

rm -f /etc/ssh/sshd_config.d/ampi-device.conf  # its old name
if [[ ${1:-} == --uninstall ]]; then
  rm -f "$DROPIN"
  sshd -t && reload_sshd
  pkill -u "$LINK_USER" 2>/dev/null || true
  rm -rf "$CONF_DIR" /run/ampi-device "$TMPFILES"
  userdel "$LINK_USER" 2>/dev/null || true
  gpasswd -d "$TOOLS_USER" "$USE_GROUP" >/dev/null 2>&1 || true
  gpasswd -d ampisignin "$USE_GROUP" >/dev/null 2>&1 || true
  groupdel "$USE_GROUP" 2>/dev/null || true
  echo "Removed. ampi-tools now says the phone isn't connected."
  exit 0
fi

KEY=${1:-}
if ! [[ $KEY =~ ^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa)\ [A-Za-z0-9+/=]{60,800}(\ [A-Za-z0-9@._-]{1,60})?$ ]]; then
  echo "Give the hub's public key (one line from ~/.ssh/ampi-hub.pub on the home computer)." >&2
  exit 1
fi
if ! id "$TOOLS_USER" >/dev/null 2>&1; then
  echo "User $TOOLS_USER is missing: run deploy/install-tools.sh first" >&2
  exit 1
fi
# The drop-in only counts if sshd_config includes sshd_config.d (Debian and Ubuntu do by default).
grep -qE '^\s*Include\s+/etc/ssh/sshd_config.d/\*\.conf' /etc/ssh/sshd_config || {
  echo "/etc/ssh/sshd_config doesn't include sshd_config.d/*.conf: add the drop-in's lines by hand" >&2
  exit 1
}
# What sshd does for everyone else (root here): it must be exactly the same after the drop-in.
EVERYONE="user=root,host=check.invalid,addr=192.0.2.1"
BEFORE=$(sshd -T -C "$EVERYONE")

echo "==> User $LINK_USER (no shell); group $USE_GROUP ($TOOLS_USER only)"
getent group "$USE_GROUP" >/dev/null || groupadd --system "$USE_GROUP"
# Its primary group is the one ampi-tools is in: the socket sshd makes for it is then group-readable to ampi-tools only.
id "$LINK_USER" >/dev/null 2>&1 || useradd --system --gid "$USE_GROUP" --no-create-home --home-dir /nonexistent \
  --shell /usr/sbin/nologin "$LINK_USER"
usermod -g "$USE_GROUP" "$LINK_USER"
usermod -aG "$USE_GROUP" "$TOOLS_USER"
# The sign-in service, for its channel to Ampi Device (TLS of its own inside: docs/COMPANION.md); also set by install-phone.sh.
if id ampisignin >/dev/null 2>&1; then usermod -aG "$USE_GROUP" ampisignin; fi

echo "==> Its key (root-owned: the hub can't add others)"
install -d -m 755 -o root -g root "$CONF_DIR"
# restrict: nothing at all; port-forwarding: then only forwarding (and sshd below allows only the remote Unix kind);
# the command: a session that asks for a shell gets nologin.
printf 'restrict,port-forwarding,command="/usr/sbin/nologin" %s\n' "$KEY" > "$CONF_DIR/authorized_keys.new"
chmod 644 "$CONF_DIR/authorized_keys.new"
mv "$CONF_DIR/authorized_keys.new" "$CONF_DIR/authorized_keys"

echo "==> /run/ampi-device (the only place it can make its socket)"
echo "d /run/ampi-device 0750 $LINK_USER $USE_GROUP -" > "$TMPFILES"
systemd-tmpfiles --create "$TMPFILES"

echo "==> sshd drop-in"
cat > "$DROPIN.new" <<EOF
# Ampi's phone link (deploy/install-device-link.sh): the hub may only offer one Unix socket here.
Match User $LINK_USER
    AuthorizedKeysFile $CONF_DIR/authorized_keys
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    # "no" would also stop the Unix-socket forward (OpenSSH 8.2, tested); "remote" with no ports to listen on allows
    # only that: no -L into this server, no TCP port opened here.
    AllowTcpForwarding remote
    PermitListen none
    AllowStreamLocalForwarding remote
    StreamLocalBindMask 0117
    StreamLocalBindUnlink yes
    AllowAgentForwarding no
    X11Forwarding no
    PermitTTY no
    PermitTunnel no
    GatewayPorts no
    ForceCommand /usr/sbin/nologin
EOF
mv "$DROPIN.new" "$DROPIN"
if ! sshd -t; then
  rm -f "$DROPIN"
  echo "sshd didn't accept the drop-in; it was removed again and nothing else in sshd changed." >&2
  exit 1
fi
if [[ $(sshd -T -C "$EVERYONE") != "$BEFORE" ]]; then
  rm -f "$DROPIN"
  echo "The drop-in would change sshd for other users too; it was removed again (nothing was reloaded)." >&2
  exit 1
fi
# And for the hub's user, exactly what it says (another drop-in's Match could win for some setting).
GOT=$(sshd -T -C "user=$LINK_USER,host=hub,addr=192.0.2.2")
for want in "allowtcpforwarding remote" "permitlisten none" "allowstreamlocalforwarding remote" "permittty no" \
            "forcecommand /usr/sbin/nologin" "x11forwarding no" "allowagentforwarding no" "permittunnel no" \
            "passwordauthentication no" "authorizedkeysfile $CONF_DIR/authorized_keys"; do
  if ! grep -qix "$want" <<< "$GOT"; then
    rm -f "$DROPIN"
    echo "For $LINK_USER, sshd wouldn't use \"$want\" (another setting wins); the drop-in was removed again." >&2
    exit 1
  fi
done
reload_sshd

echo "==> Check"
sshd -T -C "user=$LINK_USER,host=hub,addr=127.0.0.1" | grep -Ei '^(allowtcpforwarding|permitlisten|allowstreamlocalforwarding|permittty|forcecommand|streamlocalbind)' | sed 's/^/    /'
# (scripts/test-device-link.sh tried exactly this drop-in against a throwaway sshd: one socket, nothing else.)
echo "Done. Restart ampi-tools (it is now in $USE_GROUP). On the home computer: hub/ampi-hub.sh (docs/DEVICE.md)."
echo "In the tools' config.toml:"
echo '  [device]'
echo '  address = "unix:/run/ampi-device/device.sock"'

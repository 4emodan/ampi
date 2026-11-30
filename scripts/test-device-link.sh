#!/usr/bin/env bash
# Tries the sshd drop-in of deploy/install-device-link.sh against a throwaway sshd on 127.0.0.1:2299: the hub must get
# its one Unix socket and nothing else (no shell, no TCP forwards either way, no forwards to this machine's sockets).
# Needs root (sshd forwards Unix sockets only with privilege separation) on a disposable machine, e.g. WSL:
#   wsl -u root -e bash scripts/test-device-link.sh
# It uses /root/ampi-sshtest and removes it again; the drop-in applies to root there, so it checks "everyone else" as
# `nobody`.
set -u
HERE=$(cd "$(dirname "$0")/.." && pwd)
D=/root/ampi-sshtest
rm -rf "$D"; mkdir -p "$D/conf.d" "$D/run"; chmod 750 "$D/run"; mkdir -p /run/sshd
cd "$D"
ssh-keygen -q -t ed25519 -N '' -f host >/dev/null
ssh-keygen -q -t ed25519 -N '' -f hub -C ampi-hub >/dev/null
cat > sshd_config <<EOF
Include $D/conf.d/*.conf
Port 2299
ListenAddress 127.0.0.1
HostKey $D/host
PidFile $D/sshd.pid
UsePAM no
StrictModes no
AuthorizedKeysFile none
PasswordAuthentication yes
AllowTcpForwarding yes
X11Forwarding yes
EOF
EVERYONE="user=nobody,host=check.invalid,addr=192.0.2.1"
BEFORE=$(/usr/sbin/sshd -T -f sshd_config -C "$EVERYONE")
# The installer's own drop-in, with this test's user and key file.
sed -n '/^cat > "\$DROPIN.new" <<EOF$/,/^EOF$/p' "$HERE/deploy/install-device-link.sh" | sed '1d;$d' \
  | sed -e "s#\$LINK_USER#root#g" -e "s#\$CONF_DIR/authorized_keys#$D/authorized_keys#g" > conf.d/ampi-device.conf
grep -q 'Match User root' conf.d/ampi-device.conf || { echo "FAIL couldn't read the drop-in"; exit 1; }
printf 'restrict,port-forwarding,command="/usr/sbin/nologin" %s\n' "$(cat hub.pub)" > authorized_keys
fails=0
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; fails=$((fails + 1)); }
/usr/sbin/sshd -t -f sshd_config && pass "sshd -t accepts the drop-in" || fail "sshd -t"
[[ $(/usr/sbin/sshd -T -f sshd_config -C "$EVERYONE") == "$BEFORE" ]] && pass "nothing changed for other users" \
  || fail "other users' settings changed"

python3 - <<'PY' &
import socket, threading
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", 7399)); s.listen(5)
def serve(c):
    data = c.recv(100); c.sendall(b"pong:" + data); c.close()
for _ in range(10):
    c, _a = s.accept(); threading.Thread(target=serve, args=(c,)).start()
PY
ECHO=$!
/usr/sbin/sshd -D -f sshd_config -E "$D/sshd.log" &
SSHD=$!
sleep 1
SSH=(ssh -p 2299 -i hub -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR)
probe() {  # what a TCP connection to 127.0.0.1:$1 gets back
  python3 -c "
import socket
try:
    s = socket.create_connection(('127.0.0.1', $1), timeout=3); s.sendall(b'x'); print(s.recv(100) or b'closed')
except Exception as e: print('refused', type(e).__name__)" 2>&1
}

"${SSH[@]}" -N -o ExitOnForwardFailure=yes -R "$D/run/device.sock:127.0.0.1:7399" root@127.0.0.1 &
LINK=$!
sleep 2
if [[ -S $D/run/device.sock && $(stat -c %a "$D/run/device.sock") == 660 ]]; then
  r=$(python3 -c "
import socket; s = socket.socket(socket.AF_UNIX); s.connect('$D/run/device.sock'); s.sendall(b'ping'); print(s.recv(100))")
  [[ $r == *pong:ping* ]] && pass "the socket (660) reaches the hub" || fail "the socket doesn't pass data ($r)"
else
  fail "no socket, or the wrong mode"
fi
out=$("${SSH[@]}" root@127.0.0.1 id 2>&1)
[[ $out == *"not available"* || -z $out ]] && pass "no shell" || fail "a shell: $out"
"${SSH[@]}" -N -o ExitOnForwardFailure=yes -R 7402:127.0.0.1:7399 root@127.0.0.1 2>/dev/null & P=$!; sleep 2
if kill -0 $P 2>/dev/null; then fail "a TCP reverse forward"; kill $P; else pass "no TCP reverse forward"; fi
"${SSH[@]}" -N -L 7401:127.0.0.1:7399 root@127.0.0.1 2>/dev/null & P=$!; sleep 2
r=$(probe 7401); kill $P 2>/dev/null
[[ $r == *pong* ]] && fail "-L reached this machine's ports" || pass "no -L to this machine's ports"
"${SSH[@]}" -N -L "7403:$D/run/device.sock" root@127.0.0.1 2>/dev/null & P=$!; sleep 2
r=$(probe 7403); kill $P 2>/dev/null
[[ $r == *pong* ]] && fail "-L reached a Unix socket here" || pass "no -L to this machine's sockets"

kill $LINK $SSHD $ECHO 2>/dev/null
wait 2>/dev/null
rm -rf "$D"
echo "$fails failure(s)"
exit $((fails > 0))

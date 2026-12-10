#!/usr/bin/env bash
# Rehearses deploy/install-bridge.sh without a server: sudo bash scripts/test-install-bridge.sh   (Linux or WSL, as root)
# It runs the real script in a mount namespace of its own: /etc, /home, /root and /usr/local are throw-away copies there, and
# `systemctl` is a stand-in that starts what the unit and its drop-in say. The bridges are stubs; what they do is the
# contract tests' business (tests/contract/test_switch_back.py). Needs Python 3.11 or newer, as the server has; where the
# system's is older, PYTHON_HOME=/path/to/python-3.12 (the folder with bin/python3.12 in it).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }
REPO=$(cd "$(dirname "$0")/.." && pwd)
if [[ ${1:-} != inside ]]; then exec unshare -m --propagation private bash "$REPO/scripts/test-install-bridge.sh" inside; fi

T=$(mktemp -d /tmp/install-bridge.XXXXXX)
trap 'kill $(cat "$T/pid" 2>/dev/null) 2>/dev/null || true; umount -l /etc /home /root /usr/local 2>/dev/null || true; rm -rf "$T"' EXIT
mkdir -p "$T"/{etc,home/assistant/{app/.venv/bin,data,.local/bin},root,local/{lib,bin},src/{deploy,rust/dist},good,crash,badcheck}
cp -a /etc/. "$T/etc/"
cp "$REPO"/deploy/{install-bridge.sh,check.sh,claude-assistant.service} "$T/src/deploy/"
mkdir -p "$T/etc/claude-assistant" "$T/etc/systemd/system"
echo 'TG_TOKEN_TEST=not-a-token' >"$T/etc/claude-assistant/env"
cp "$REPO/deploy/claude-assistant.service" "$T/etc/systemd/system/"
grep -q '^assistant:' "$T/etc/passwd" || echo 'assistant:x:54321:54321::/home/assistant:/bin/bash' >>"$T/etc/passwd"
grep -q '^assistant:' "$T/etc/group" || echo 'assistant:x:54321:' >>"$T/etc/group"
grep -q '^assistant:' "$T/etc/shadow" || echo 'assistant:*:19000:0:99999:7:::' >>"$T/etc/shadow"

if [[ -n ${PYTHON_HOME:-} ]]; then
  cp -a "$PYTHON_HOME" "$T/local/python"
  ln -s "$(cd "$PYTHON_HOME/bin" && ls -d python3.1[1-9] | head -1 | sed "s|^|/usr/local/python/bin/|")" "$T/local/bin/python3"
fi

# The stubs: each says which one it is in $T/who, and has the pid the unit sees.
stub() { # FILE NAME CHECK_STATUS BODY
  printf '#!/bin/bash\nif [[ " $* " == *" --check "* ]]; then echo "check by %s, token ${TG_TOKEN_TEST:-none}, as $(id -un)"; exit %s; fi\necho "%s AMPI_PYTHON=${AMPI_PYTHON:-}" >%s/who\n%s\n' \
    "$2" "$3" "$2" "$T" "$4" >"$1"
  chmod 755 "$1"
}
APP=$T/home/assistant/app
stub "$APP/.venv/bin/claude-assistant" python 0 'exec sleep 1000'
ln -s /usr/bin/python3 "$APP/.venv/bin/python"
for d in good crash badcheck; do printf '#!/bin/sh\n# mcp %s\n' $d >"$T/$d/permission-mcp"; done
stub "$T/good/ampi-bridge" rust 0 'exec sleep 1000'
stub "$T/crash/ampi-bridge" crashing 0 'sleep 1; exit 1'
stub "$T/badcheck/ampi-bridge" badcheck 1 'exec sleep 1000'
echo 'db_path = "data/bridge.sqlite3"' >"$T/home/assistant/config.toml"
python3 - "$T/home/assistant/data/bridge.sqlite3" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("CREATE TABLE t (x)")
db.execute("INSERT INTO t VALUES (42)")
db.commit()
PY
cat >"$T/local/bin/systemctl" <<EOF
#!/usr/bin/env python3
import os, pathlib, re, signal, subprocess, sys, time
T = pathlib.Path("$T")
UNIT = pathlib.Path("/etc/systemd/system/claude-assistant.service")
EOF
cat >>"$T/local/bin/systemctl" <<'EOF'
pid_file = T / "pid"
def pid():
    """The main process, 0 when it is gone (a zombie is gone too)."""
    try:
        n = int(pid_file.read_text())
        return 0 if pathlib.Path(f"/proc/{n}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z" else n
    except (OSError, ValueError):
        return 0
with open(T / "log", "a") as f:
    print(*sys.argv[1:], file=f)
cmd = sys.argv[1]
if cmd == "show":
    for arg in [a for i, a in enumerate(sys.argv) if sys.argv[i - 1] == "-p"]:
        print({"MainPID": pid(), "ActiveState": "active" if pid() else "failed", "NRestarts": 0}.get(arg, "now"))
elif cmd == "stop":
    if pid():
        os.kill(pid(), signal.SIGTERM)
        while pid():
            time.sleep(0.05)
elif cmd == "start" and not pid():
    starts, env = [], dict(os.environ)
    drop = pathlib.Path(f"{UNIT}.d/rust.conf")
    for line in (UNIT.read_text() + (drop.read_text() if drop.exists() else "")).splitlines():
        if line.startswith("ExecStart="):
            starts = [*starts, line[10:]] if line[10:] else []
        elif line.startswith("Environment=AMPI"):
            env.update([line[12:].split("=", 1)])
    assert len(starts) == 1, starts
    child = subprocess.Popen(starts[0].split(), env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    pid_file.write_text(str(child.pid))
    time.sleep(0.2)
EOF
chmod 755 "$T/local/bin/systemctl"
printf '#!/bin/sh\necho "(journal)"\n' >"$T/local/bin/journalctl"
chmod 755 "$T/local/bin/journalctl" "$T" "$T/home" "$T/home/assistant" "$T/etc"

for d in etc home root; do mount --bind "$T/$d" "/$d"; done
mount --bind "$T/local" /usr/local
export PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin WATCH_SECONDS=3
python3 -c 'import tomllib' || { echo "Needs Python 3.11+: set PYTHON_HOME" >&2; exit 1; }
DROPIN=/etc/systemd/system/claude-assistant.service.d/rust.conf

manifest() { (cd "$T/$1" && echo "# needs glibc 2.31 or newer: ampi-bridge" && sha256sum ampi-bridge permission-mcp) >"$T/src/rust/dist/manifest.txt"; }
run() { STATUS=0; OUT=$(bash "$T/src/deploy/install-bridge.sh" "$@" 2>&1) || STATUS=$?; }
ok() { echo "ok: $1"; }
fail() { echo "FAILED: $1 (status $STATUS)"; echo "$OUT"; exit 1; }
is() { [[ $(cut -d' ' -f1 "$T/who") == "$1" && -n $(systemctl show x -p MainPID --value | grep -v '^0$') ]]; }
copies() { find /root/ampi-bridge-backups -name '*.sqlite3' 2>/dev/null | wc -l; }

systemctl start claude-assistant.service
is python || { echo "the rehearsal itself is broken" >&2; exit 1; }

run --status; [[ $STATUS == 0 && $OUT == *"bridge: Python"* ]] || fail "--status"; ok "--status"
run; [[ $STATUS == 1 ]] || fail "no argument"; ok "no argument is refused"

manifest crash; run --rust "$T/good"
[[ $STATUS == 1 && $OUT == *"the manifest says"* && ! -e /usr/local/lib/ampi-bridge ]] && is python || fail "a wrong hash"; ok "a wrong hash changes nothing"

manifest badcheck; before=$(systemctl show x -p MainPID --value); run --rust "$T/badcheck"
[[ $STATUS == 1 && $OUT == *"nothing was switched"* && ! -e $DROPIN && $(systemctl show x -p MainPID --value) == "$before" ]] || fail "a failed check"; ok "a failed check leaves the running bridge alone"

manifest crash; run --rust "$T/crash"
[[ $STATUS == 1 && $OUT == *"Back on the Python bridge"* && ! -e $DROPIN && $(copies) == 1 ]] && is python || fail "a crashing bridge"; ok "a bridge that does not stay up is taken back"

mv /home/assistant/data/bridge.sqlite3 "$T/aside"; manifest good; before=$(systemctl show x -p MainPID --value); run --rust "$T/good"
[[ $STATUS == 1 && $OUT == *"no database at"* && $(systemctl show x -p MainPID --value) == "$before" ]] || fail "no database"; ok "no database: the running bridge is left alone"
mv "$T/aside" /home/assistant/data/bridge.sqlite3

run --rust "$T/good"
[[ $STATUS == 0 && $OUT == *"check by rust, token not-a-token, as assistant"* && $OUT == *"bridge: Rust"* && $(copies) == 2 ]] && is rust || fail "the switch"
grep -qx 'rust AMPI_PYTHON=/home/assistant/app/.venv/bin/python' "$T/who" || fail "AMPI_PYTHON"
[[ $(stat -c '%U %a' /usr/local/lib/ampi-bridge/ampi-bridge /usr/local/lib/ampi-bridge/permission-mcp | sort -u) == "root 755" ]] || fail "the owner of the binaries"
[[ $(stat -c %a /root/ampi-bridge-backups) == 700 ]] || fail "the backups' folder"
for f in /root/ampi-bridge-backups/*; do
  [[ $(stat -c %a "$f") == 600 && $(python3 -c 'import sqlite3, sys; print(sqlite3.connect(sys.argv[1]).execute("SELECT x FROM t").fetchone()[0])' "$f") == 42 ]] || fail "the copy $f"
done
ok "the switch"

systemctl stop x; stub /usr/local/lib/ampi-bridge/ampi-bridge rust 0 'sleep 1000 & wait'; systemctl start x; run --python
[[ $STATUS == 1 && $OUT == *"run is going on"* && -e $DROPIN ]] && is rust || fail "a run going on"; ok "refused while a run is going on"

run --python --force
[[ $STATUS == 0 && $OUT == *"bridge: Python"* && ! -e $DROPIN && ! -e ${DROPIN%/*} && $(copies) == 3 ]] && is python || fail "the way back"; ok "--python --force goes back"
run --python; [[ $STATUS == 0 && $OUT == *"in use already"* ]] && is python || fail "--python twice"; ok "--python twice does nothing"
echo "OK"

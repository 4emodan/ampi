#!/usr/bin/env bash
# Switches the Telegram bridge between Python and Rust (docs/rust/stage2-bridge.md, section 13). Run as root from a
# checkout, after install.sh:
#   sudo bash deploy/install-bridge.sh --rust DIR [--force]   DIR holds ampi-bridge and permission-mcp (sha256 in rust/dist/manifest.txt)
#   sudo bash deploy/install-bridge.sh --python [--force]     back to the Python bridge (which stays installed)
#   sudo bash deploy/install-bridge.sh --status
# The switch is a systemd drop-in (claude-assistant.service.d/rust.conf); the unit, its hardening, the config, the
# secrets file and the database stay as they are. Both directions first stop the bridge and copy the database.
# It refuses while a Claude run is going on, since a restart ends it; --force switches anyway.
# If the Rust bridge does not stay up, the script goes back to the Python one by itself.
set -euo pipefail

UNIT=claude-assistant.service
APP=/home/assistant/app
CONF=/home/assistant/config.toml
PY=$APP/.venv/bin/python
LIB=/usr/local/lib/ampi-bridge
BINARIES=(ampi-bridge permission-mcp)
DROPIN_DIR=/etc/systemd/system/$UNIT.d
DROPIN=$DROPIN_DIR/rust.conf
BACKUPS=/root/ampi-bridge-backups
WATCH_SECONDS=${WATCH_SECONDS:-30}
SRC=$(cd "$(dirname "$0")/.." && pwd)
MANIFEST=$SRC/rust/dist/manifest.txt
[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }

MODE="" DIR="" FORCE=0
while (($#)); do
  case $1 in
    --rust) [[ -z $MODE ]] || { echo "one of --rust, --python, --status" >&2; exit 1; }
      MODE=rust; shift; DIR=${1:-}; [[ -n $DIR && $DIR != -* ]] || { echo "--rust needs the folder of the binaries" >&2; exit 1; } ;;
    --python | --status) [[ -z $MODE ]] || { echo "one of --rust, --python, --status" >&2; exit 1; }; MODE=${1#--} ;;
    --force) FORCE=1 ;;
    *) echo "unknown argument $1" >&2; exit 1 ;;
  esac
  shift
done
[[ -n $MODE ]] || { echo "Give --rust DIR, --python or --status" >&2; exit 1; }
[[ -f /etc/systemd/system/$UNIT ]] || { echo "Install the bridge first (deploy/install.sh)" >&2; exit 1; }

prop() { systemctl show "$UNIT" -p "$1" --value; }

status() {
  if [[ -f $DROPIN ]]; then echo "bridge: Rust ($LIB/ampi-bridge)"; else echo "bridge: Python"; fi
  echo "state: $(prop ActiveState), since $(prop ActiveEnterTimestamp), restarts $(prop NRestarts)"
}
if [[ $MODE == status ]]; then status; exit 0; fi

# A file's sha256 against the manifest in this checkout; fails loudly.
verify() {
  local name=$1 file=$2 want have
  [[ -f $file && ! -L $file ]] || { echo "$file isn't a plain file" >&2; return 1; }
  [[ -f $MANIFEST ]] || { echo "$MANIFEST is missing: the manifest comes with the checkout" >&2; return 1; }
  want=$(awk -v n="$name" '$2 == n { print $1 }' "$MANIFEST")
  [[ $want =~ ^[0-9a-f]{64}$ ]] || { echo "$MANIFEST has no sha256 for $name" >&2; return 1; }
  have=$(sha256sum "$file" | cut -d' ' -f1)
  [[ $have == "$want" ]] || { echo "$file has sha256 $have, the manifest says $want: not installed" >&2; return 1; }
}

# The bridge starts a process only for a Claude run (or a watcher's step), so any child means work in progress.
refuse_if_busy() {
  local main
  main=$(prop MainPID)
  if [[ ${main:-0} != 0 ]] && pgrep -P "$main" >/dev/null; then
    if ((FORCE)); then echo "==> A run is going on; --force: it will be stopped"; return 0; fi
    echo "A Claude run is going on, and a switch would stop it. Try again when it is done, or add --force." >&2
    exit 1
  fi
}

# The bridge's database, as config.py finds it (a relative path is relative to the config).
database() {
  python3 - "$CONF" <<'PY'
import os, sys, tomllib
with open(sys.argv[1], "rb") as f:
    path = tomllib.load(f).get("db_path", "data/bridge.sqlite3")
if path.startswith("~/"):
    path = "/home/assistant" + path[1:]
path = os.path.normpath(os.path.join(os.path.dirname(sys.argv[1]), path))
if not os.path.isfile(path):
    sys.exit(f"no database at {path}")
print(path)
PY
}

# A consistent copy of the database, made while no bridge runs. Prints where it is.
backup() {
  install -d -o root -g root -m 700 "$BACKUPS"
  python3 - "$DB" "$BACKUPS/bridge-$(date -u +%Y%m%dT%H%M%SZ)-before-$MODE.sqlite3" <<'PY'
import os, pathlib, sqlite3, sys
path, dest = sys.argv[1:]
os.umask(0o077)
src = sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True)
dst = sqlite3.connect(dest)
src.backup(dst)
bad = dst.execute("PRAGMA integrity_check").fetchone()[0]
src.close()
dst.close()
if bad != "ok":
    sys.exit(f"the copy of the database is damaged: {bad}")
print(f"    database copy: {dest}")
PY
}

write_dropin() {
  install -d -o root -g root -m 755 "$DROPIN_DIR"
  # AMPI_PYTHON runs the social MCP server, which stays Python. The empty ExecStart= clears the Python bridge's.
  printf '[Service]\nEnvironment=AMPI_PYTHON=%s\nExecStart=\nExecStart=%s --config %s\n' "$PY" "$LIB/ampi-bridge" "$CONF" >"$DROPIN"
  chmod 644 "$DROPIN"
  systemctl daemon-reload
}

drop_dropin() {
  rm -f "$DROPIN"
  rmdir "$DROPIN_DIR" 2>/dev/null || true
  systemctl daemon-reload
}

# Starts the unit and watches it: the same process must still be running after WATCH_SECONDS.
start_and_watch() {
  local pid i
  systemctl reset-failed "$UNIT" 2>/dev/null || true
  systemctl start "$UNIT" || return 1
  pid=$(prop MainPID)
  [[ ${pid:-0} != 0 ]] || return 1
  for ((i = 0; i < WATCH_SECONDS; i++)); do
    sleep 1
    [[ $(prop ActiveState) == active && $(prop MainPID) == "$pid" ]] || return 1
  done
}

if [[ $MODE == rust ]]; then
  [[ -x $PY ]] || { echo "$PY is missing: run deploy/install.sh first" >&2; exit 1; }
  echo "==> Verifying the binaries"
  for b in "${BINARIES[@]}"; do verify "$b" "$DIR/$b" || exit 1; done
  refuse_if_busy
  echo "==> Installing to $LIB"
  install -d -o root -g root -m 755 "$LIB"
  for b in "${BINARIES[@]}"; do
    tmp=$(mktemp "$LIB/.$b.XXXXXX")
    install -o root -g root -m 755 "$DIR/$b" "$tmp"
    verify "$b" "$tmp" || { rm -f "$tmp"; exit 1; }  # (what was copied, not what was looked at before)
    mv -f "$tmp" "$LIB/$b"
  done
  echo "==> Checking the config, the bot tokens and claude with the Rust bridge"
  bash "$SRC/deploy/check.sh" "$LIB/ampi-bridge" || { echo "The check failed: nothing was switched." >&2; exit 1; }
else
  [[ -f $DROPIN ]] || { echo "The Python bridge is the one in use already."; exit 0; }
fi

DB=$(database)  # (before anything is stopped)
refuse_if_busy  # (again: the check took a while)
echo "==> Stopping the bridge"
# From here on, however the script ends, a bridge is running.
trap 'systemctl start "$UNIT" || true' EXIT
systemctl stop "$UNIT"
echo "==> Copying the database"
backup

if [[ $MODE == rust ]]; then
  write_dropin
  echo "==> Starting the Rust bridge and watching it for $WATCH_SECONDS s"
  if ! start_and_watch; then
    echo "The Rust bridge did not stay up. Its last lines:" >&2
    journalctl -u "$UNIT" -n 20 --no-pager -o cat >&2 || true
    systemctl stop "$UNIT" || true
    drop_dropin
    systemctl reset-failed "$UNIT" 2>/dev/null || true
    systemctl start "$UNIT"
    trap - EXIT
    echo "Back on the Python bridge." >&2
    status >&2
    exit 1
  fi
else
  drop_dropin
  echo "==> Starting the Python bridge and watching it for $WATCH_SECONDS s"
  start_and_watch || { echo "The Python bridge did not stay up: journalctl -u $UNIT" >&2; exit 1; }
fi
trap - EXIT
status

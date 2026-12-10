#!/usr/bin/env bash
# The release builds of the Rust parts, on Linux or in WSL:
#   scripts/rust-release.sh            the dashboard (docs/rust/stage1b-dashboard.md, section 10)
#   scripts/rust-release.sh bridge     the Telegram bridge (docs/rust/stage2-bridge.md, sections 13 and 25)
# Copies the binaries to rust/dist/ (they are not committed) and writes their lines `SHA256  NAME` in
# rust/dist/manifest.txt (committed; the other build's lines stay). The install scripts check the binaries against
# it. Nothing here installs or deploys anything.
#
# dash:   ampi-dash, a static musl binary.
# bridge: ampi-bridge and permission-mcp, for x86_64-unknown-linux-gnu (the owner's answer to Q1: they bundle C code).
#         They may need only glibc's own libraries, no newer than GLIBC_MAX; the manifest notes the version they need.
#
# A missing target is not installed by this script; it prints the command and stops.
# As in scripts/rust-check.sh, the shared crates' git URL is redirected to a local checkout for this one
# process through an environment variable (SHARED_CRATES overrides the path); no git config is written.
set -euo pipefail

WHAT=${1:-dash}
case $WHAT in
  dash) TARGET=x86_64-unknown-linux-musl NAMES=(ampi-dash) FEATURES=() ;;
  # switchable: a build that refuses to start when a part is missing or AMPI_PYTHON is not set.
  bridge) TARGET=x86_64-unknown-linux-gnu NAMES=(ampi-bridge permission-mcp) FEATURES=(--features ampi-bridge/switchable) ;;
  *) echo "usage: scripts/rust-release.sh [dash|bridge]" >&2; exit 2 ;;
esac
GLIBC_MAX=2.39 # (the server's: Ubuntu 24.04)
cd "$(dirname "$0")/../rust"
ROOT=$(pwd)
# shellcheck disable=SC1090
[[ -f $HOME/.cargo/env ]] && source "$HOME/.cargo/env"
command -v cargo >/dev/null 2>&1 || { echo "cargo is not installed" >&2; exit 1; }

have_target() {
  if command -v rustup >/dev/null 2>&1; then
    rustup target list --installed 2>/dev/null | grep -qx "$TARGET"
  else
    [[ -d $(rustc --print sysroot)/lib/rustlib/$TARGET ]]
  fi
}
if ! have_target; then
  echo "The Rust target $TARGET is not installed. Install it, then run this again:" >&2
  echo "    rustup target add $TARGET" >&2
  exit 1
fi

SHARED=${SHARED_CRATES:-/mnt/c/Users/AL/Projects/Shared-crates}
[[ -d $SHARED/.git ]] || { echo "Shared-crates not found at $SHARED (set SHARED_CRATES)" >&2; exit 1; }
export GIT_CONFIG_PARAMETERS="'url.file://$SHARED.insteadof=ssh://git@shared-crates.invalid/shared-crates.git'"
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$HOME/.cargo-targets/ampi-$WHAT-rel}
# Paths of this machine stay out of the binary (the panic messages and debug paths).
export RUSTFLAGS="${RUSTFLAGS:-} --remap-path-prefix=$ROOT=/build --remap-path-prefix=$HOME=/home"

ARGS=(--release --locked --target "$TARGET" "${FEATURES[@]}")
for n in "${NAMES[@]}"; do ARGS+=(-p "$n"); done
echo "==> cargo build ${ARGS[*]}"
cargo build "${ARGS[@]}"

DIST=$ROOT/dist
MANIFEST=$DIST/manifest.txt
mkdir -p "$DIST"
touch "$MANIFEST"
for n in "${NAMES[@]}"; do
  BIN=$CARGO_TARGET_DIR/$TARGET/release/$n
  [[ -f $BIN ]] || { echo "the build left no $BIN" >&2; exit 1; }
  # Cargo's release profile strips already (rust/Cargo.toml); this only makes sure of it.
  if command -v strip >/dev/null 2>&1 && file "$BIN" | grep -q 'not stripped'; then
    strip "$BIN"
  fi
  NOTE=""
  if [[ $WHAT == bridge ]]; then
    NEEDED=$(readelf -dW "$BIN" | awk '/\(NEEDED\)/ { gsub(/[][]/, "", $NF); print $NF }')
    [[ -n $NEEDED ]] || { echo "readelf found no libraries in $n" >&2; exit 1; }
    OTHER=$(grep -vxE 'lib(c|m|dl|rt|pthread|gcc_s)\.so\.[0-9]+|ld-linux-x86-64\.so\.2' <<<"$NEEDED" || true)
    [[ -z $OTHER ]] || { echo "$n needs more than glibc: $OTHER" >&2; exit 1; }
    GLIBC=$(readelf -VW "$BIN" | grep -oE 'GLIBC_[0-9]+(\.[0-9]+)+' | sed 's/GLIBC_//' | sort -uV | tail -1)
    [[ -n $GLIBC && $(printf '%s\n' "$GLIBC" "$GLIBC_MAX" | sort -V | tail -1) == "$GLIBC_MAX" ]] ||
      { echo "$n needs glibc '$GLIBC'; the server has $GLIBC_MAX" >&2; exit 1; }
    NOTE="# needs glibc $GLIBC or newer: $n"
  fi
  install -m 755 "$BIN" "$DIST/$n"
  HASH=$(sha256sum "$DIST/$n" | cut -d' ' -f1)
  [[ $HASH =~ ^[0-9a-f]{64}$ ]] || { echo "no sha256 of $n" >&2; exit 1; }
  # The format the install scripts read: awk '$2 == NAME { print $1 }'. Only this binary's lines are replaced.
  awk -v n="$n" '/^#/ ? $NF != n : $2 != n' "$MANIFEST" >"$MANIFEST.new"
  [[ -z $NOTE ]] || printf '%s\n' "$NOTE" >>"$MANIFEST.new"
  printf '%s  %s\n' "$HASH" "$n" >>"$MANIFEST.new"
  mv -f "$MANIFEST.new" "$MANIFEST"
  echo "$n: $(stat -c %s "$DIST/$n") bytes, sha256 $HASH"
  [[ -z $NOTE ]] || echo "    $NOTE"
done

echo "==> done. Commit rust/dist/manifest.txt; on the server:"
if [[ $WHAT == bridge ]]; then
  echo "    sudo bash deploy/install-bridge.sh --rust FOLDER_OF_THE_TWO_BINARIES"
else
  echo "    sudo bash deploy/install-dash.sh --rust PATH_TO_ampi-dash"
fi

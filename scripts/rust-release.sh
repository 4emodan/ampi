#!/usr/bin/env bash
# The release build of the Rust dashboard (docs/rust/stage1b-dashboard.md, section 10), on Linux or in WSL:
#   scripts/rust-release.sh
# Builds a static musl binary (`cargo build --release --locked --target x86_64-unknown-linux-musl`), copies it to
# rust/dist/ampi-dash and writes rust/dist/manifest.txt, the one line `SHA256  ampi-dash` that
# `deploy/install-dash.sh --rust PATH` checks the binary against. The OWNER runs this and commits the manifest
# (rust/dist/ampi-dash itself is not committed); nothing here installs or deploys anything.
#
# The musl target is not installed by this script. If it is missing, the script prints the command and stops:
#   rustup target add x86_64-unknown-linux-musl
# As in scripts/rust-check.sh, the shared crates' git URL is redirected to a local checkout for this one
# process through an environment variable (SHARED_CRATES overrides the path); no git config is written.
set -euo pipefail

TARGET=x86_64-unknown-linux-musl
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
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$HOME/.cargo-targets/ampi-dash-rel}
# Paths of this machine stay out of the binary (the panic messages and debug paths).
export RUSTFLAGS="${RUSTFLAGS:-} --remap-path-prefix=$ROOT=/build --remap-path-prefix=$HOME=/home"

echo "==> cargo build --release --locked --target $TARGET"
cargo build --release --locked --target "$TARGET" -p ampi-dash

BIN=$CARGO_TARGET_DIR/$TARGET/release/ampi-dash
[[ -f $BIN ]] || { echo "the build left no $BIN" >&2; exit 1; }
# Cargo's release profile strips already (rust/Cargo.toml); this only makes sure of it.
if command -v strip >/dev/null 2>&1 && file "$BIN" | grep -q 'not stripped'; then
  strip "$BIN"
fi

DIST=$ROOT/dist
mkdir -p "$DIST"
install -m 755 "$BIN" "$DIST/ampi-dash"
HASH=$(sha256sum "$DIST/ampi-dash" | cut -d' ' -f1)
[[ $HASH =~ ^[0-9a-f]{64}$ ]] || { echo "no sha256 of the binary" >&2; exit 1; }
# The format deploy/install-dash.sh's verify_rust reads: awk '$2 == "ampi-dash" { print $1 }'.
printf '%s  ampi-dash\n' "$HASH" > "$DIST/manifest.txt"

echo "==> done"
echo "binary:   $DIST/ampi-dash ($(stat -c %s "$DIST/ampi-dash") bytes)"
echo "manifest: $DIST/manifest.txt"
echo "sha256:   $HASH"
echo "Commit rust/dist/manifest.txt; on the server: sudo bash deploy/install-dash.sh --rust PATH_TO_ampi-dash"

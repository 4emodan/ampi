#!/usr/bin/env bash
# The Rust checks of Ampi's dashboard (docs/rust/stage1b-dashboard.md), on Linux or in WSL:
#   scripts/rust-check.sh            fmt, clippy -D warnings, tests (all --locked), the Leptos grep, cargo-deny if installed
# The shared crates (unix-rpc, web-session) are pinned by git URL and rev; this script redirects the URL to the local
# checkout for this one process only, through an environment variable (never a git config):
#   SHARED_CRATES=/path/to/Shared-crates scripts/rust-check.sh
# In WSL the default is the Windows checkout, C:\Users\AL\Projects\Shared-crates.
set -euo pipefail

cd "$(dirname "$0")/../rust"
# shellcheck disable=SC1090
[[ -f $HOME/.cargo/env ]] && source "$HOME/.cargo/env"

SHARED=${SHARED_CRATES:-/mnt/c/Users/AL/Projects/Shared-crates}
[[ -d $SHARED/.git ]] || { echo "Shared-crates not found at $SHARED (set SHARED_CRATES)" >&2; exit 1; }
# WSL's git 2.25 ignores GIT_CONFIG_COUNT/KEY/VALUE, so the older GIT_CONFIG_PARAMETERS form is used.
export GIT_CONFIG_PARAMETERS="'url.file://$SHARED.insteadof=ssh://git@shared-crates.invalid/shared-crates.git'"
# A working tree on a Windows drive is slow to build in: keep the build outside it.
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$HOME/.cargo-targets/ampi-dash}

echo "==> cargo fmt --check"
cargo fmt --check

echo "==> cargo clippy"
cargo clippy --all-targets --locked -- -D warnings

echo "==> cargo test"
cargo test --locked

echo "==> Leptos rules (no hydrate, no islands, no #[server], no inner_html, no style attribute, no <style>, no <script>)"
bad=0
src=(crates/ampi-dash/src)
# Cargo manifests: only the ssr feature.
if grep -nE '"(hydrate|islands|csr|nightly|default)"|features *= *\[[^]]*(hydrate|islands|csr)' crates/*/Cargo.toml; then bad=1; fi
if grep -rnE 'leptos[^=]*= *\{' crates/*/Cargo.toml | grep -v 'default-features = false'; then bad=1; fi
for pat in 'hydrate' 'islands?' '#\[ *server' 'inner_html' '\.style\(' '\bstyle *[=:]' 'attr:style' '"style"' '<style' '<script' 'leptos_meta' 'unsafe '; do
  if grep -rniE --include='*.rs' -e "$pat" "${src[@]}"; then echo "banned: $pat" >&2; bad=1; fi
done
# The stylesheet and every other asset: nothing that loads anything.
if grep -nE '@import|url\(' crates/ampi-dash/assets/*.css; then echo "banned: the stylesheet loads something" >&2; bad=1; fi
[[ $bad == 0 ]] || { echo "the Leptos grep failed" >&2; exit 1; }

echo "==> cargo-deny"
if command -v cargo-deny >/dev/null 2>&1 && [[ -f deny.toml ]]; then
  cargo deny --locked check
else
  echo "WARNING: cargo-deny is not installed (or rust/deny.toml is missing): licences, advisories and bans are NOT checked." >&2
  echo "         The owner installs it (cargo install cargo-deny --locked) and adds rust/deny.toml from the README's dependency list." >&2
fi

echo "OK"

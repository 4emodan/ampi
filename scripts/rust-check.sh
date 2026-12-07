#!/usr/bin/env bash
# The Rust checks of Ampi's dashboard (docs/rust/stage1b-dashboard.md), on Linux or in WSL:
#   scripts/rust-check.sh            fmt, clippy -D warnings, tests (all --locked), the Leptos checks (a grep and the resolved features), cargo-deny if installed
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

echo "==> Leptos rules (ssr only: no hydrate, no csr, no islands, no #[server], no inner_html, no style attribute, no <style>, no <script>)"
bad=0
src=crates/ampi-dash/src
css=crates/ampi-dash/assets
# Fail closed: a path that is missing, or a grep that fails (exit 2), is a failure, not "nothing found".
[[ -d $src && -d $css ]] || { echo "the Leptos grep: $src or $css is missing" >&2; exit 2; }
shopt -s nullglob
sheets=("$css"/*.css)
shopt -u nullglob
((${#sheets[@]})) || { echo "the Leptos grep: no stylesheet in $css" >&2; exit 2; }
# Runs grep; found = a banned thing (prints it), none = fine, anything else = the check itself failed.
banned() {
  local what=$1 rc=0
  shift
  grep "$@" || rc=$?
  case $rc in
    0) echo "banned: $what" >&2; bad=1 ;;
    1) ;;
    *) echo "the Leptos grep failed to run ($what, exit $rc)" >&2; exit 2 ;;
  esac
}
for pat in 'hydrate' 'islands?' '#\[ *server' 'inner_html' '\.style\(' '\bstyle *[=:]' 'attr:style' '"style"' '<style' '<script' 'leptos_meta' 'unsafe '; do
  banned "$pat" -rniE --include='*.rs' -e "$pat" "$src"
done
# The stylesheet and every other asset: nothing that loads anything.
banned "the stylesheet loads something" -nE '@import|url\(' "${sheets[@]}"
# Leptos's resolved features (not the lines of a Cargo.toml): only ssr, and what ssr itself implies.
command -v python3 >/dev/null 2>&1 || { echo "the Leptos feature check needs python3" >&2; exit 2; }
cargo metadata --format-version 1 --locked | python3 -c '
import json, sys
m = json.load(sys.stdin)
pkgs = {p["id"]: p for p in m["packages"]}
nodes = [n for n in m["resolve"]["nodes"] if pkgs[n["id"]]["name"] == "leptos"]
if len(nodes) != 1:
    sys.exit("expected exactly one leptos in the build, found %d" % len(nodes))
feats = pkgs[nodes[0]["id"]]["features"]
allowed, todo = set(), ["ssr"]
while todo:
    f = todo.pop()
    if f not in allowed:
        allowed.add(f)
        todo += [x for x in feats.get(f, []) if "/" not in x and not x.startswith("dep:")]
enabled = set(nodes[0]["features"])
if enabled & {"hydrate", "csr", "islands"} or not enabled <= allowed or "ssr" not in enabled:
    sys.exit("leptos features %s: only ssr (with %s) is allowed" % (sorted(enabled), sorted(allowed)))
print("    leptos features:", ", ".join(sorted(enabled)))
' || bad=1
[[ $bad == 0 ]] || { echo "the Leptos grep failed" >&2; exit 1; }
echo "==> cargo-deny"
if command -v cargo-deny >/dev/null 2>&1 && [[ -f deny.toml ]]; then
  cargo deny --locked check
else
  echo "WARNING: cargo-deny is not installed (or rust/deny.toml is missing): licences, advisories and bans are NOT checked." >&2
  echo "         The owner installs it (cargo install cargo-deny --locked) and adds rust/deny.toml from the README's dependency list." >&2
fi

echo "OK"

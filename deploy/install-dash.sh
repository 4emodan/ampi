#!/usr/bin/env bash
# The dashboard on the web (https://HOST/ampi/), docs/DASHBOARD.md. Run as root from a checkout, after install-tools.sh:
#   sudo bash deploy/install-dash.sh HOST          HOST: this server's public IPv4 address
#   sudo bash deploy/install-dash.sh --uninstall
# The dashboard runs as dash.py (Python) or as the Rust binary (docs/rust/stage1b-dashboard.md, section 10 and P9):
#   sudo bash deploy/install-dash.sh --rust PATH_TO_BINARY        switch to the Rust binary (its sha256 must be in rust/dist/manifest.txt)
#   sudo bash deploy/install-dash.sh --python                     switch back to dash.py (which stays installed)
#   sudo bash deploy/install-dash.sh HOST --rust PATH_TO_BINARY   install, then switch
# The switch is a systemd drop-in (ampi-dash.service.d/rust.conf); the socket, user, environment file and hardening stay.
# It opens port 443, installs Certbot in /opt/certbot-ampi (apart from the system's) and gets a Let's Encrypt certificate.
# By running it you accept Let's Encrypt's Subscriber Agreement. Nothing on port 80 changes, except the path it checks.
set -euo pipefail

CERTBOT_VERSION=${CERTBOT_VERSION:-}
DASH=ampidash
LIB=/usr/local/lib/ampi-dash
LE=(--config-dir /etc/letsencrypt-ampi --work-dir /var/lib/letsencrypt-ampi --logs-dir /var/log/letsencrypt-ampi)
SRC=$(cd "$(dirname "$0")/.." && pwd)
SITE80=${SITE80:-/etc/nginx/sites-available/dashboard}
CONF=/home/ampitools/config.toml
BIN=$LIB/ampi-dash
DROPIN_DIR=/etc/systemd/system/ampi-dash.service.d
DROPIN=$DROPIN_DIR/rust.conf
MANIFEST=$SRC/rust/dist/manifest.txt
[[ $EUID -eq 0 ]] || { echo "Run as root" >&2; exit 1; }

HOST="" RUST_BIN="" PYTHON=0 UNINSTALL=0
while (($#)); do
  case $1 in
    --uninstall) UNINSTALL=1 ;;
    --python) PYTHON=1 ;;
    --rust) shift; RUST_BIN=${1:-}; [[ -n $RUST_BIN ]] || { echo "--rust needs the path of the binary" >&2; exit 1; } ;;
    -*) echo "unknown option $1" >&2; exit 1 ;;
    *) [[ -z $HOST ]] || { echo "one HOST only" >&2; exit 1; }; HOST=$1 ;;
  esac
  shift
done
if ((UNINSTALL)) && [[ -n $HOST$RUST_BIN || $PYTHON == 1 ]]; then echo "--uninstall stands alone" >&2; exit 1; fi
if [[ -n $RUST_BIN && $PYTHON == 1 ]]; then echo "--rust and --python exclude each other" >&2; exit 1; fi

SITE80=$(readlink -f "$SITE80" 2>/dev/null || echo "$SITE80")

# The Rust binary's sha256 against the manifest in this checkout; fails loudly.
verify_rust() {
  local file=$1 want have
  [[ -f $file && ! -L $file ]] || { echo "$file isn't a plain file" >&2; return 1; }
  [[ -f $MANIFEST ]] || { echo "$MANIFEST is missing: the manifest comes with the checkout" >&2; return 1; }
  want=$(awk '$2 == "ampi-dash" || $2 == "*ampi-dash" { print $1 }' "$MANIFEST")
  [[ $want =~ ^[0-9a-f]{64}$ ]] || { echo "$MANIFEST has no sha256 for ampi-dash" >&2; return 1; }
  have=$(sha256sum "$file" | cut -d' ' -f1)
  [[ $have == "$want" ]] || { echo "$file has sha256 $have, the manifest says $want: not installed" >&2; return 1; }
}

# Installs the verified binary (checked again as installed) and the drop-in, then restarts the service (the socket stays).
use_rust() {
  local tmp
  install -d -o root -g root -m 755 "$LIB"
  tmp=$(mktemp "$LIB/.ampi-dash.XXXXXX")
  install -o root -g root -m 755 "$RUST_BIN" "$tmp"
  verify_rust "$tmp" || { rm -f "$tmp"; exit 1; }
  mv -f "$tmp" "$BIN"
  install -d -o root -g root -m 755 "$DROPIN_DIR"
  printf '[Service]\nExecStart=\nExecStart=%s\n' "$BIN" > "$DROPIN"  # (the empty line clears dash.py's)
  chmod 644 "$DROPIN"
  systemctl daemon-reload
  systemctl restart ampi-dash.service
  echo "Now the Rust binary: $BIN"
}

use_python() {
  rm -f "$DROPIN"
  rmdir "$DROPIN_DIR" 2>/dev/null || true
  systemctl daemon-reload
  systemctl restart ampi-dash.service
  echo "Now dash.py."
}

# A switch on its own needs the service installed already.
if [[ -z $HOST ]] && ((! UNINSTALL)); then
  [[ -n $RUST_BIN || $PYTHON == 1 ]] || { echo "Give this server's public IPv4 address, or --rust BINARY, --python or --uninstall" >&2; exit 1; }
  [[ -f /etc/systemd/system/ampi-dash.service && -d $LIB ]] || { echo "Install the dashboard first (HOST)" >&2; exit 1; }
  if [[ -n $RUST_BIN ]]; then verify_rust "$RUST_BIN" || exit 1; use_rust; else use_python; fi
  exit 0
fi
[[ -z $RUST_BIN ]] || verify_rust "$RUST_BIN" || exit 1  # (before anything is changed)

# Writes (or, with "", removes) our own marked lines in config.toml; nothing else there is touched.
web_config() {
  [[ -f $CONF ]] || return 0
  python3 - "$CONF" "$1" <<'PY'
import os, re, stat, sys, tempfile, tomllib
path, url = sys.argv[1:]
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)  # (the folder is the service's: its files aren't taken on trust)
st = os.fstat(fd)
if not stat.S_ISREG(st.st_mode) or st.st_uid != 0:
    sys.exit(f"{path} isn't a file of root's")
with os.fdopen(fd, encoding="utf-8") as f:
    text = f.read()
a, b = "# >>> ampi-dash", "# <<< ampi-dash"
if text.count(a) == text.count(b) == 1 and text.index(a) < text.index(b):
    text = text[:text.index(a)].rstrip("\n") + "\n" + text[text.index(b) + len(b):].lstrip("\n")
elif a in text or b in text:
    sys.exit(f"{path}: the ampi-dash lines were changed by hand; edit [web] yourself")
text = re.sub(r'\n\n\[web\]\nurl = "https://[0-9.]+"\n\Z', "\n", text)  # as an earlier installer wrote it
if url:
    if "web" in tomllib.loads(text):
        sys.exit(f"{path} already has a [web] section of its own")
    text = text.rstrip("\n") + f'\n\n{a}\n[web]\nurl = "{url}"\n{b}\n'
tomllib.loads(text)
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))  # a new file, only root's
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(text)
    f.flush()
    os.fchown(f.fileno(), st.st_uid, st.st_gid)
    os.fchmod(f.fileno(), st.st_mode & 0o777)
os.replace(tmp, path)
PY
}

if ((UNINSTALL)); then
  systemctl disable --now ampi-dash.socket ampi-dash.service ampi-cert.timer 2>/dev/null || true
  rm -f /etc/nginx/sites-enabled/ampi /etc/nginx/sites-available/ampi /etc/nginx/conf.d/ampi-limits.conf
  sed -i '\#include /etc/nginx/snippets/ampi-acme.conf;#d' "$SITE80" 2>/dev/null || true
  rm -f /etc/nginx/snippets/ampi-acme.conf
  nginx -t && systemctl reload nginx
  [[ ! -f /etc/ampi-dash/ufw ]] || ufw --force delete allow 443/tcp >/dev/null 2>&1 || true
  rm -rf "$DROPIN_DIR"  # (named outright: the glob below does not remove a directory)
  rm -f "$BIN"
  rm -f /etc/systemd/system/ampi-dash.s* /etc/systemd/system/ampi-cert.*
  systemctl daemon-reload
  web_config ""
  rm -rf "$LIB" /etc/ampi-dash /opt/certbot-ampi
  userdel "$DASH" 2>/dev/null || true
  systemctl restart ampi-tools
  echo "Removed (the certificate's folder /etc/letsencrypt-ampi is kept)."
  exit 0
fi

[[ $HOST =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "Give this server's public IPv4 address" >&2; exit 1; }
ip -4 -o addr show | grep -qF " $HOST/" || { echo "$HOST isn't an address of this server" >&2; exit 1; }
[[ $CERTBOT_VERSION =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Set CERTBOT_VERSION (5.10.0 or newer)" >&2; exit 1; }
[[ -f $SITE80 ]] || { echo "$SITE80 is missing" >&2; exit 1; }

grep -q '^DASH_USER' /home/ampitools/app/src/ampi_tools/server.py || { echo "Install the current ampi-tools first" >&2; exit 1; }
nginx -t 2>/dev/null || { nginx -t || true; echo "nginx's present configuration has an error: not touching it" >&2; exit 1; }

echo "==> The service"
getent group "$DASH" >/dev/null || groupadd --system "$DASH"
id "$DASH" >/dev/null 2>&1 || useradd --system --gid "$DASH" --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$DASH"
install -d -o root -g root -m 755 "$LIB" "$LIB/static" /etc/ampi-dash
install -o root -g root -m 644 "$SRC/src/ampi_dash/dash.py" "$LIB/dash.py"
for f in index.html abilities.html topics.html watchers.html activity.html given.html setup.html phone.html hub.css hub.js home.js \
    abilities.js topics.js watchers.js activity.js given.js setup.js phone.js; do
  install -o root -g root -m 644 "$SRC/src/ampi_tools/hub_static/$f" "$LIB/static/$f"
done
printf 'AMPI_DASH_URL=https://%s\n' "$HOST" > /etc/ampi-dash/env
for f in ampi-dash.socket ampi-dash.service ampi-cert.service ampi-cert.timer; do
  install -m 644 "$SRC/deploy/$f" "/etc/systemd/system/$f"
done
systemctl daemon-reload
systemctl enable --now ampi-dash.socket >/dev/null 2>&1
systemctl try-restart ampi-dash.service

echo "==> Port 80: only the path Let's Encrypt checks"
install -d -o root -g root -m 755 /var/www/acme /var/www/acme/.well-known /var/www/acme/.well-known/acme-challenge
printf 'location ^~ /.well-known/acme-challenge/ { root /var/www/acme; default_type text/plain; try_files $uri =404; }\n' \
  > /etc/nginx/snippets/ampi-acme.conf
probe=$(head -c 12 /dev/urandom | od -An -tx1 | tr -d ' \n')
printf '%s' "$probe" > "/var/www/acme/.well-known/acme-challenge/$probe"
chmod 644 "/var/www/acme/.well-known/acme-challenge/$probe"
reached() { [[ $(curl -s --max-time 10 "http://$HOST/.well-known/acme-challenge/$probe") == "$probe" ]]; }
if ! reached; then
  before=$(mktemp /root/nginx-site80-before-ampi.XXXXXX)
  cp -a "$SITE80" "$before"
  put_back() { cat "$before" > "$SITE80"; nginx -t -q && systemctl reload nginx; rm -f "/var/www/acme/.well-known/acme-challenge/$probe"; }
  grep -qF 'include /etc/nginx/snippets/ampi-acme.conf;' "$SITE80" || \
    sed -i '0,/^[[:space:]]*server_name .*;/s##&\n    include /etc/nginx/snippets/ampi-acme.conf;#' "$SITE80"
  nginx -t 2>/dev/null || { put_back; echo "nginx refused the change to $SITE80; put back" >&2; exit 1; }
  systemctl reload nginx
  sleep 1
  reached || { put_back; echo "$SITE80 isn't the site on port 80 (or it sends everything elsewhere); put back" >&2; exit 1; }
  echo "    $SITE80 changed (one line); before: $before"
fi
rm -f "/var/www/acme/.well-known/acme-challenge/$probe"

echo "==> Certbot $CERTBOT_VERSION"
if [[ $(/opt/certbot-ampi/bin/certbot --version 2>/dev/null) != "certbot $CERTBOT_VERSION" ]]; then
  python3 -m venv --clear /opt/certbot-ampi
  /opt/certbot-ampi/bin/pip install -q --disable-pip-version-check --only-binary :all: "certbot==$CERTBOT_VERSION"
fi
get() {
  /opt/certbot-ampi/bin/certbot certonly "${LE[@]}" --non-interactive --agree-tos --register-unsafely-without-email \
    --preferred-profile shortlived --webroot -w /var/www/acme --cert-name ampi --keep-until-expiring --renew-with-new-domains --ip-address "$HOST" "$@"
}
cert=/etc/letsencrypt-ampi/live/ampi/fullchain.pem
if [[ ! -f $cert ]] || ! openssl x509 -in "$cert" -noout -checkip "$HOST" | grep -q 'does match' \
    || ! openssl x509 -in "$cert" -noout -checkend 43200 >/dev/null; then
  echo "    a trial first (Let's Encrypt's test server)"
  get --dry-run -q
  get -q
fi
openssl x509 -in /etc/letsencrypt-ampi/live/ampi/fullchain.pem -noout -issuer -enddate -ext subjectAltName

echo "==> HTTPS: only /ampi/"
install -m 644 "$SRC/deploy/nginx-ampi-limits.conf" /etc/nginx/conf.d/ampi-limits.conf
sed "s/@HOST@/$HOST/g" "$SRC/deploy/nginx-ampi.conf" > /etc/nginx/sites-available/ampi
ln -sfn ../sites-available/ampi /etc/nginx/sites-enabled/ampi
nginx -t 2>/dev/null || { rm -f /etc/nginx/sites-enabled/ampi; nginx -t; echo "nginx refused the new site; left out" >&2; exit 1; }
# the sign-in link carries its key in the query: the site must keep no access log
grep -Eq "^[[:space:]]*access_log[[:space:]]+off;" /etc/nginx/sites-available/ampi || { rm -f /etc/nginx/sites-enabled/ampi; echo "the site config has no 'access_log off;': left out" >&2; exit 1; }
systemctl reload nginx
systemctl enable --now ampi-cert.timer >/dev/null 2>&1
if ! ufw status | grep -q '^443/tcp'; then
  ufw allow 443/tcp comment ampi-dash >/dev/null
  touch /etc/ampi-dash/ufw  # ours to remove
fi

echo "==> ampi-tools"
web_config "https://$HOST"
systemctl restart ampi-tools
sleep 3

if [[ -n $RUST_BIN ]]; then
  echo "==> The Rust binary"
  use_rust
  sleep 1
fi

echo "==> Check"
if [[ -f $DROPIN ]]; then  # the Rust binary has no /api/: its pages are answered signed out (401) without a cookie
  curl -sS -o /dev/null -w '    sign-in page (no key, so refused): %{http_code}\n' "https://$HOST/ampi/login"
  curl -sS -o /dev/null -w '    without signing in: %{http_code}\n' "https://$HOST/ampi/"
else
  curl -sS -o /dev/null -w '    page: %{http_code}\n' "https://$HOST/ampi/"
  curl -sS -o /dev/null -w '    without signing in: %{http_code}\n' -H 'X-Ampi-Hub: web' "https://$HOST/ampi/api/overview"
fi
curl -sS -o /dev/null -w '    anything else: %{http_code}\n' "https://$HOST/"
echo "Done. Send /dashboard to Ampi."

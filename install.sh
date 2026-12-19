#!/usr/bin/env bash
# Install the snoepautomaat web interface on Ubuntu Server (22.04 / 24.04)
# and show it full screen with Ubuntu Frame + WPE WebKit kiosk.
#
#   sudo ./install.sh                 # server + kiosk screen
#   sudo ./install.sh --no-kiosk      # only the web server
#   sudo ./install.sh --show-cursor   # keep the mouse pointer on the kiosk screen
#                                     # (hidden by default: touchscreen)
#   sudo ./install.sh --update        # used by update.sh: refresh code, keep everything else
#   sudo ./install.sh --revbank-key=/path/to/id_ed25519
#                                     # ssh key for RevBank (default: looks for an id_ed25519)
#
# Re-running is safe. Products, pictures and the admin login live in
# /var/lib/snoep and are never touched. Settings: /etc/default/snoep.
set -euo pipefail

main() {
APP_DIR=/opt/snoep
DATA_DIR=/var/lib/snoep
APP_USER=snoep
CONFIG=/etc/default/snoep
UNIT=/etc/systemd/system/snoep.service
PW_TOOL=/usr/local/bin/snoep-set-password
PACKAGES=(python3 python3-aiohttp python3-serial python3-pil python3-paho-mqtt python3-pyzbar python3-ldap3 openssh-client curl)
KIOSK=1
HIDE_CURSOR=1
UPDATE=0
REVBANK_KEY_SRC=""

for arg in "$@"; do
  case "$arg" in
    --no-kiosk)    KIOSK=0 ;;
    --hide-cursor) HIDE_CURSOR=1 ;;   # default, kept for old commands
    --show-cursor) HIDE_CURSOR=0 ;;
    --update)      UPDATE=1 ;;
    --revbank-key=*) REVBANK_KEY_SRC="${arg#*=}" ;;
    -h|--help)     sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 1 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  exec sudo "$0" "$@"
fi

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
step() { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }

# On update, keep the kiosk the way it was installed.
if [[ $UPDATE == 1 ]] && ! snap list wpe-webkit-mir-kiosk &>/dev/null; then
  KIOSK=0
fi

# ---------------------------------------------------------------- packages
if dpkg -s "${PACKAGES[@]}" &>/dev/null; then
  step "Packages already installed"
else
  step "Installing packages"
  apt-get update
  apt-get install -y "${PACKAGES[@]}"
fi

# ---------------------------------------------------------------- user, files
step "Service user '$APP_USER' (member of dialout for /dev/ttyACM*)"
if ! id "$APP_USER" &>/dev/null; then
  useradd --system --no-create-home --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER"
fi
usermod -aG dialout "$APP_USER"

step "Copying app to $APP_DIR"
install -d -o root -g root "$APP_DIR"
rm -rf "$APP_DIR/static"
cp -r "$SRC_DIR/server/." "$APP_DIR/"
rm -rf "$APP_DIR/data" "$APP_DIR/__pycache__"   # dev leftovers; real data is in $DATA_DIR
chmod 755 "$APP_DIR/app.py"

install -d -o "$APP_USER" -g "$APP_USER" -m 750 "$DATA_DIR"
chown -R "$APP_USER:$APP_USER" "$DATA_DIR"

# ---------------------------------------------------------------- config
if [[ ! -f "$CONFIG" ]]; then
  step "Writing default config $CONFIG"
  cat > "$CONFIG" <<'EOF'
# Snoepautomaat web interface settings. Restart after editing:
#   sudo systemctl restart snoep
#
# Kiosk page (the screen on the machine). Customers can only pick filled slots.
# 0.0.0.0 = reachable from the network, 127.0.0.1 = only this computer.
SNOEP_HOST=0.0.0.0
SNOEP_PORT=8080
# "auto" picks the first USB serial device, or set e.g. /dev/ttyACM0 or
# /dev/serial/by-id/usb-Arduino...
SNOEP_SERIAL=auto
SNOEP_BAUD=115200
EOF
fi
# Settings added in later versions.
grep -q '^SNOEP_ADMIN_PORT=' "$CONFIG" || cat >> "$CONFIG" <<'EOF'

# Admin portal (products, prices, pictures, keypad). Needs a login.
# Set or change the login with:  sudo snoep-set-password
SNOEP_ADMIN_HOST=0.0.0.0
SNOEP_ADMIN_PORT=80
EOF
grep -q '^SNOEP_MQTT=' "$CONFIG" || printf '\n# MQTT broker for the space state (blue DJO / orange Bitlair theme). Empty = off.\nSNOEP_MQTT=mqtt.bitlair.nl\n' >> "$CONFIG"
grep -q '^SNOEP_REVBANK=' "$CONFIG" || cat >> "$CONFIG" <<EOF

# RevBank over ssh: prices come from RevBank and the kiosk only sells through it
# (customers pay with their RevBank name). Products need a barcode to be for sale.
# Empty SNOEP_REVBANK = off (manual prices, no payment).
SNOEP_REVBANK=bank@bank.bitlair.nl
SNOEP_REVBANK_PORT=22
SNOEP_REVBANK_KEY=$DATA_DIR/.ssh/id_ed25519
EOF
grep -q '^SNOEP_DATA=' "$CONFIG" || printf '\n# Products, pictures and admin login.\nSNOEP_DATA=%s\n' "$DATA_DIR" >> "$CONFIG"
# iButton payments: LDAP settings in their own file, readable only by root and the
# service (it holds the LDAP admin password). Never overwritten once it exists.
LDAP_CONFIG=/etc/snoep/ldap.env
install -d -m 755 /etc/snoep
if [[ ! -f "$LDAP_CONFIG" ]]; then
  step "Creating $LDAP_CONFIG (fill it in for iButton payments)"
  install -m 640 -o root -g "$APP_USER" /dev/null "$LDAP_CONFIG"
  cat > "$LDAP_CONFIG" <<'EOF'
# iButton payments: Bitlair's LDAP gives the RevBank account of a scanned iButton.
# Fill in all four, then: sudo systemctl restart snoep
# Check one:  sudo -u snoep python3 /opt/snoep/app.py ldap-lookup 33801c2a050000ba
BITLAIR_LDAP_URL=
BITLAIR_LDAP_ADMIN_DN=
BITLAIR_LDAP_ADMIN_PASSWORD=
BITLAIR_LDAP_SEARCH_BASE=
# Only for an ldaps:// server with a self-signed certificate:
# BITLAIR_LDAP_TLS_VERIFY=no
EOF
fi
chown root:"$APP_USER" "$LDAP_CONFIG"
chmod 640 "$LDAP_CONFIG"

# shellcheck disable=SC1090
source "$CONFIG"
PORT="${SNOEP_PORT:-8080}"
ADMIN_PORT="${SNOEP_ADMIN_PORT:-80}"

# ---------------------------------------------------------------- service
step "Installing systemd service"
KIOSK_RELOAD=""
if [[ $KIOSK == 1 ]]; then
  # The kiosk browser does not retry a page that failed to load, so once the
  # server answers, (re)load the kiosk. '-' ignores failures, '+' runs it as
  # root (snap restart needs that), '$$' is a literal '$' for systemd.
  KIOSK_RELOAD="ExecStartPost=-+/bin/sh -c 'for i in \$\$(seq 30); do curl -sf http://127.0.0.1:${PORT}/api/status >/dev/null && break; sleep 1; done; snap restart --no-wait wpe-webkit-mir-kiosk'"
fi
cat > "$UNIT" <<EOF
[Unit]
Description=Snoepautomaat web interface
After=network.target

[Service]
Environment=SNOEP_DATA=$DATA_DIR
EnvironmentFile=$CONFIG
ExecStart=/usr/bin/python3 $APP_DIR/app.py
$KIOSK_RELOAD
User=$APP_USER
Group=$APP_USER
SupplementaryGroups=dialout
# allows the admin portal on port 80 without running as root
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat > "$PW_TOOL" <<EOF
#!/bin/sh
# Set or change the snoepautomaat admin login.
set -e
[ "\$(id -u)" -eq 0 ] || exec sudo "\$0" "\$@"
. $CONFIG
exec runuser -u $APP_USER -- env SNOEP_DATA="\${SNOEP_DATA:-$DATA_DIR}" /usr/bin/python3 $APP_DIR/app.py set-password "\$@"
EOF
chmod 755 "$PW_TOOL"

# ---------------------------------------------------------------- RevBank ssh key
if [[ -n "${SNOEP_REVBANK:-}" ]]; then
  step "RevBank ($SNOEP_REVBANK)"
  KEY="${SNOEP_REVBANK_KEY:-$DATA_DIR/.ssh/id_ed25519}"
  if [[ -n "$REVBANK_KEY_SRC" || ! -f "$KEY" ]]; then
    # The service runs as $APP_USER and can't read other users' ~/.ssh, so it gets its own copy.
    src="$REVBANK_KEY_SRC"
    if [[ -z "$src" ]]; then
      for candidate in "${SUDO_USER:+$(getent passwd "$SUDO_USER" | cut -d: -f6)/.ssh/id_ed25519}" /root/.ssh/id_ed25519; do
        [[ -n "$candidate" && -f "$candidate" ]] && { src="$candidate"; break; }
      done
    fi
    if [[ -n "$src" && -f "$src" ]]; then
      install -d -o "$APP_USER" -g "$APP_USER" -m 700 "$(dirname "$KEY")"
      install -o "$APP_USER" -g "$APP_USER" -m 600 "$src" "$KEY"
      [[ -f "$src.pub" ]] && install -o "$APP_USER" -g "$APP_USER" -m 644 "$src.pub" "$KEY.pub"
      echo "Copied the RevBank ssh key from $src to $KEY"
    else
      echo "No ssh key for RevBank found. Run again with --revbank-key=/path/to/id_ed25519"
    fi
  fi
  if [[ -f "$KEY" ]]; then
    # One harmless command ('abort') checks the key and records the host key.
    # Only exit code 255 means ssh itself failed; RevBank may end 'abort' with another
    # non-zero code (Bitlair's does), which still means it was reached.
    rc=0
    out="$(runuser -u "$APP_USER" -- ssh -i "$KEY" -p "${SNOEP_REVBANK_PORT:-22}" -o BatchMode=yes -o ConnectTimeout=10 \
         -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="${SNOEP_DATA:-$DATA_DIR}/revbank_known_hosts" \
         -o LogLevel=ERROR "$SNOEP_REVBANK" -- abort 2>&1)" || rc=$?
    if [[ $rc -ne 255 ]]; then
      echo "RevBank reachable."
    else
      echo "RevBank NOT reachable with $KEY. Products stay 'niet beschikbaar' until it is."
      echo "ssh said: ${out:-nothing}"
      echo "Check: sudo -u $APP_USER ssh -i $KEY $SNOEP_REVBANK -- abort"
    fi
  fi
fi

systemctl daemon-reload
systemctl enable snoep
systemctl restart snoep

# ---------------------------------------------------------------- admin login
if [[ ! -f "${SNOEP_DATA:-$DATA_DIR}/admin.json" ]]; then
  if [[ -t 0 ]]; then
    step "Choose the admin login for the management portal"
    "$PW_TOOL"
  else
    echo "No admin login yet. Set one with: sudo snoep-set-password"
  fi
fi

# ---------------------------------------------------------------- kiosk
if [[ $KIOSK == 1 ]]; then
  step "Ubuntu Frame and WPE WebKit kiosk"
  command -v snap >/dev/null || apt-get install -y snapd
  snap list ubuntu-frame &>/dev/null || snap install ubuntu-frame
  snap list wpe-webkit-mir-kiosk &>/dev/null || snap install wpe-webkit-mir-kiosk
  snap connect wpe-webkit-mir-kiosk:wayland 2>/dev/null || true

  snap set wpe-webkit-mir-kiosk url="http://localhost:${PORT}"
  # Ubuntu Frame draws the mouse pointer itself, so hide it there (Mir option cursor=null).
  frame_config="$(snap get ubuntu-frame config 2>/dev/null || true)"
  if [[ $HIDE_CURSOR == 1 ]]; then want="cursor=null"; else want=""; fi
  if [[ "$frame_config" != "$want" ]]; then
    snap set ubuntu-frame config="$want"
    snap list ubuntu-frame &>/dev/null && snap restart ubuntu-frame >/dev/null 2>&1 || true
  fi
  snap set ubuntu-frame daemon=true
  snap set wpe-webkit-mir-kiosk daemon=true
fi

# ---------------------------------------------------------------- check
step "Checking"
ok=1
for p in "$PORT" "$ADMIN_PORT"; do
  [[ $p == 0 ]] && continue
  for _ in $(seq 20); do curl -s -o /dev/null "http://127.0.0.1:$p/" && continue 2; sleep 1; done
  ok=0
  echo "Nothing answers on port $p."
done
if [[ $ok == 0 ]]; then
  echo "See: journalctl -u snoep -n 30   (is another web server like apache or nginx using port $ADMIN_PORT?)"
  journalctl -u snoep -n 15 --no-pager || true
fi
[[ $KIOSK == 1 ]] && { snap restart wpe-webkit-mir-kiosk >/dev/null || true; }

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
ADMIN_URL="http://${IP:-<this-machine>}"; [[ $ADMIN_PORT != 80 ]] && ADMIN_URL+=":$ADMIN_PORT"
step "Done"
cat <<EOF
Kiosk page:     http://${IP:-<this-machine>}:${PORT}
Admin portal:   ${ADMIN_URL}        (login: sudo snoep-set-password to set/change)
Service:        sudo systemctl status snoep    |  logs: journalctl -u snoep -f
Config:         $CONFIG
iButton LDAP:   $LDAP_CONFIG
Data:           ${SNOEP_DATA:-$DATA_DIR}
Update later:   sudo $SRC_DIR/update.sh
EOF
if [[ $KIOSK == 1 ]]; then
cat <<EOF
Rotation:       sudo $SRC_DIR/rotate-screen.sh
EOF
fi
if ! ls /dev/ttyACM* /dev/ttyUSB* &>/dev/null; then
  echo
  echo "Note: no Arduino found yet (/dev/ttyACM* or /dev/ttyUSB*). Plug it in; the server picks it up automatically."
fi
}

# Wrapped in main so bash reads the whole script before running it
# (update.sh may replace this file while it runs).
main "$@"

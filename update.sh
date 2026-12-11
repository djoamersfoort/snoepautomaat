#!/usr/bin/env bash
# Update the snoepautomaat software on this machine.
#
#   sudo ./update.sh                    get the latest code, reinstall it, flash the Arduino
#   sudo ./update.sh --system           also upgrade Ubuntu packages and refresh the snaps
#   sudo ./update.sh --no-firmware      leave the Arduino alone
#   sudo ./update.sh --force-firmware   flash the Arduino even if it already has this build
#
# Where the new code comes from:
#   - this folder is a git checkout  -> git pull
#   - otherwise                      -> copy the new folder over this one first
#                                       (scp / rsync / USB stick), then run this
#
# The Arduino is flashed with avrdude from arduino/firmware/snoep_keypad.hex
# (built with arduino/build.sh), only when that file changed since the last flash.
# Products, pictures, the admin login, settings and the screen rotation are kept.
# A backup of the product data is made in /var/backups/snoep first.
set -euo pipefail

main() {
  if [[ $EUID -ne 0 ]]; then
    exec sudo "$0" "$@"
  fi
  local src system=0 firmware=1 force_firmware=0 pull=1
  src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  for arg in "$@"; do
    case "$arg" in
      --system) system=1 ;;
      --no-firmware) firmware=0 ;;
      --force-firmware) force_firmware=1 ;;
      --no-pull) pull=0 ;;   # internal: used after this script updated itself
      -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
      *) echo "Unknown option: $arg" >&2; exit 1 ;;
    esac
  done
  step() { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }

  if [[ $pull == 1 && -d $src/.git ]]; then
    step "Pulling latest code"
    local owner before; owner="$(stat -c %U "$src")"   # don't leave root-owned files in the checkout
    before="$(sha256sum "$src/update.sh")"
    runuser -u "$owner" -- git -C "$src" pull --ff-only
    if [[ "$(sha256sum "$src/update.sh")" != "$before" ]]; then
      step "update.sh itself changed, running the new version"
      exec "$src/update.sh" --no-pull "$@"
    fi
  elif [[ $pull == 1 ]]; then
    step "Not a git checkout: installing the code that is in $src"
  fi

  local data=/var/lib/snoep
  [[ -f /etc/default/snoep ]] && data="$(. /etc/default/snoep; echo "${SNOEP_DATA:-$data}")"
  if [[ -d $data ]]; then
    step "Backing up $data"
    install -d -m 700 /var/backups/snoep
    local file
    file="/var/backups/snoep/snoep-$(date +%Y%m%d-%H%M%S).tar.gz"
    tar -czf "$file" -C "$(dirname "$data")" "$(basename "$data")"
    echo "$file"
    # keep the 10 newest backups
    ls -1t /var/backups/snoep/snoep-*.tar.gz | tail -n +11 | xargs -r rm -f
  fi

  if [[ $system == 1 ]]; then
    step "Upgrading Ubuntu packages and snaps"
    apt-get update
    apt-get upgrade -y
    snap refresh
  fi

  if [[ $firmware == 1 ]]; then
    flash_firmware "$src" "$data" "$force_firmware" || true   # never block the software update
  fi

  # Reinstalls the code and (re)starts the service, also after flashing stopped it.
  exec "$src/install.sh" --update
}

# Find the Arduino the same way the server does (SNOEP_SERIAL or the first USB serial port).
find_port() {
  local setting=auto
  [[ -f /etc/default/snoep ]] && setting="$(. /etc/default/snoep; echo "${SNOEP_SERIAL:-auto}")"
  if [[ $setting != auto ]]; then
    if [[ -e $setting ]]; then echo "$setting"; fi
    return 0
  fi
  local p
  for p in /dev/serial/by-id/* /dev/ttyACM* /dev/ttyUSB*; do
    if [[ -e $p ]]; then echo "$p"; return 0; fi
  done
  return 0
}

flash_firmware() {
  local src=$1 data=$2 force=$3
  local hex="$src/arduino/firmware/snoep_keypad.hex"
  local built_from="$src/arduino/firmware/snoep_keypad.source.sha256"
  local sketch="$src/arduino/snoep_keypad/snoep_keypad.ino"
  local stamp="$data/firmware.flashed"

  step "Arduino firmware"
  if [[ ! -f $hex ]]; then
    echo "No $hex yet (build it with arduino/build.sh). Skipping the Arduino."
    return 0
  fi
  if [[ -f $built_from && "$(cat "$built_from")" != "$(sha256sum "$sketch" | cut -d' ' -f1)" ]]; then
    echo "The sketch changed after the .hex was built: run arduino/build.sh and commit arduino/firmware/."
    if [[ $force != 1 ]]; then
      echo "Skipping the Arduino (use --force-firmware to flash the old build anyway)."
      return 0
    fi
  fi
  local hex_sha; hex_sha="$(sha256sum "$hex" | cut -d' ' -f1)"
  if [[ $force != 1 && -f $stamp && "$(cat "$stamp")" == "$hex_sha" ]]; then
    echo "Already up to date."
    return 0
  fi

  command -v avrdude >/dev/null || { apt-get install -y avrdude || return 1; }
  local port; port="$(find_port)"
  if [[ -z $port ]]; then
    echo "No Arduino found (/dev/serial/by-id, ttyACM, ttyUSB). Skipping; run update.sh again once it is plugged in."
    return 0
  fi

  local cfg=/etc/default/snoep mcu=atmega328p programmer=arduino bauds="115200 57600"
  if [[ -f $cfg ]]; then
    mcu="$(. "$cfg"; echo "${SNOEP_AVR_MCU:-$mcu}")"
    programmer="$(. "$cfg"; echo "${SNOEP_AVR_PROGRAMMER:-$programmer}")"
    bauds="$(. "$cfg"; echo "${SNOEP_AVR_BAUD:-$bauds}")"
  fi

  # The server holds the serial port; stop it while flashing (install.sh starts it again).
  systemctl stop snoep 2>/dev/null || true
  echo "Flashing $hex to $port ($mcu)"
  echo "Note: the Arduino resets, so the machine's power relay may click briefly."
  local baud
  for baud in $bauds; do   # new Nano/Uno bootloader: 115200, old Nano bootloader: 57600
    echo "Trying $baud baud..."
    if avrdude -q -p "$mcu" -c "$programmer" -P "$port" -b "$baud" -D -U "flash:w:$hex:i"; then
      echo "$hex_sha" > "$stamp"
      chown --reference="$data" "$stamp" 2>/dev/null || true
      echo "Arduino updated."
      return 0
    fi
  done
  echo "Flashing failed at every speed ($bauds). The Arduino keeps its old firmware."
  echo "Check the port and board, or set SNOEP_AVR_MCU / SNOEP_AVR_BAUD in /etc/default/snoep."
  return 1
}

step() { printf '\n\033[1;33m==> %s\033[0m\n' "$*"; }

# Wrapped in main so bash reads the whole script before git pull replaces it.
main "$@"
